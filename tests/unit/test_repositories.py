"""离线验证选购隔离、版本留痕和运行恢复。所有数据仅存在每个用例自己的临时库。"""

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import RepositoryError, StorageError
from pickpilot.core.models import EvidenceRecord, RunStatus
from pickpilot.core.repositories import (
    CaseRepository,
    EvidenceRepository,
    PriceRepository,
    ProductRepository,
    RunRepository,
)
from pickpilot.core.storage import FileRecord, scope_digest

pytestmark = pytest.mark.asyncio

type Sessions = async_sessionmaker[AsyncSession]
OBSERVED = datetime(2026, 1, 1, 15, tzinfo=timezone(timedelta(hours=8)))


async def test_new_revision_keeps_prices_results_and_source_references(
    sessions: Sessions, case_id: UUID, config_snapshot: ConfigSnapshot
) -> None:
    # 同一套餐改价，原体验证据仍可复用。后续修改输入对象不应污染早先快照。
    settings = config_snapshot.config
    settings.credential_refs.database = "仅本机可见的虚构凭据名"
    inputs = {"条件": ["短绒地毯"]}
    async with sessions.begin() as session:
        runs = RunRepository(session)
        old = await runs.create(case_id, inputs=inputs, config=ConfigSnapshot(7, settings))
        inputs["条件"].append("木地板")
        assert old.inputs == {"条件": ["短绒地毯"]}
        product = await ProductRepository(session).add(
            case_id, old.id, name="清扫机 B", details={"店铺": "甲", "套餐": "基础版"}
        )
        price = await PriceRepository(session).add(
            case_id,
            old.id,
            product_id=product.id,
            amount=Decimal("10000.50"),
            currency="CNY",
            source="公开标价",
            checked_at=OBSERVED,
        )
        evidence = await EvidenceRepository(session).add(
            case_id,
            old.id,
            product_id=product.id,
            source="授权评测",
            observed_at=OBSERVED,
            details={"位置": "视频 00:05"},
        )
        await runs.transition(
            case_id, old.id, status=RunStatus.COMPLETED, result={"首选": "A", "理由": "价差"}
        )
        new = await runs.create(
            case_id, inputs=inputs, config=config_snapshot, parent_run_id=old.id
        )
        reused = await ProductRepository(session).reuse(
            case_id, new.id, source_product_id=product.id
        )
        await EvidenceRepository(session).reuse(
            case_id, new.id, source_evidence_id=evidence.id, product_id=reused.id
        )
        # 复用候选不会把旧价格变成新一轮的有效报价。
        assert await PriceRepository(session).list(case_id, new.id) == []
        await PriceRepository(session).add(
            case_id,
            new.id,
            product_id=reused.id,
            amount=Decimal("9000.125"),
            currency="CNY",
            source="用户提供",
            checked_at=OBSERVED + timedelta(hours=1),
            valid_until=OBSERVED + timedelta(hours=2),
            conditions={"会员": True},
        )
        await runs.transition(case_id, new.id, status=RunStatus.COMPLETED, result={"首选": "B"})

    # 换会话回读，避免只验证进程内的对象。
    async with sessions.begin() as session:
        runs = RunRepository(session)
        first, second = await runs.history(case_id)
        assert (first.revision, second.revision, second.parent_run_id) == (1, 2, old.id)
        assert first.inputs == {"条件": ["短绒地毯"]}
        assert second.inputs == inputs
        assert first.config_version == first.config_snapshot["version"] == 7
        assert "credential_refs" not in first.config_snapshot["config"]
        assert "仅本机可见的虚构凭据名" not in str(first.config_snapshot)
        assert second.config_version == config_snapshot.version

        before = await runs.snapshot(case_id, first.id)
        after = await runs.snapshot(case_id, second.id)
        assert before.run.result == {"首选": "A", "理由": "价差"}
        assert after.run.result == {"首选": "B"}
        assert [row.id for row in before.prices] == [price.id]
        assert before.prices[0].amount == Decimal("10000.50")
        assert [p.source_product_id for p in after.products] == [product.id]
        assert after.products[0].details == before.products[0].details
        assert [p.amount for p in after.prices] == [Decimal("9000.125")]
        assert after.prices[0].conditions == {"会员": True}
        assert after.prices[0].valid_until == OBSERVED + timedelta(hours=2)
        assert after.prices[0].checked_at == datetime(2026, 1, 1, 8, tzinfo=UTC)
        assert [row.source_evidence_id for row in after.evidence] == [evidence.id]
        assert after.evidence[0].observed_at == before.evidence[0].observed_at == OBSERVED
        with pytest.raises(RepositoryError):
            await ProductRepository(session).add(case_id, old.id, name="迟到的结果")
        with pytest.raises(RepositoryError):
            await runs.transition(case_id, first.id, status=RunStatus.RUNNING)


async def test_ownership_and_lineage_are_checked_on_both_reads_and_writes(
    sessions: Sessions, case_id: UUID, run_id: UUID, config_snapshot: ConfigSnapshot
) -> None:
    async with sessions.begin() as session:
        cases, runs = CaseRepository(session), RunRepository(session)
        products, prices = ProductRepository(session), PriceRepository(session)
        evidence = EvidenceRepository(session)
        other = await cases.create("另一份礼物")
        other_run = await runs.create(other.id, inputs={}, config=config_snapshot)
        assert {c.id for c in await cases.list()} == {case_id, other.id}
        product = await products.add(case_id, run_id, name="同名候选")
        note = await evidence.add(
            case_id, run_id, source="体验记录", product_id=product.id, observed_at=OBSERVED
        )
        with pytest.raises(RepositoryError):
            await runs.create(other.id, inputs={}, config=config_snapshot, parent_run_id=run_id)
        with pytest.raises(RepositoryError):
            await runs.get(other.id, run_id)
        with pytest.raises(RepositoryError):
            await products.add(other.id, run_id, name="串用")
        assert await products.list(other.id, run_id) == []
        assert await evidence.list(other.id, run_id) == []
        assert [r.id for r in await runs.history(other.id)] == [other_run.id]

        later = await runs.create(case_id, inputs={}, config=config_snapshot, parent_run_id=run_id)
        foreign = await products.add(other.id, other_run.id, name="同名候选")
        same_name = await products.add(case_id, later.id, name=product.name)
        # 来源版本既要同属一个选购，也必须更早，不能反向或自我引用。
        for source_id in (foreign.id, same_name.id):
            with pytest.raises(RepositoryError):
                await products.reuse(case_id, later.id, source_product_id=source_id)
        with pytest.raises(RepositoryError):
            await products.reuse(case_id, run_id, source_product_id=same_name.id)
        for wrong_product in (product.id, foreign.id):
            with pytest.raises(RepositoryError):
                await prices.add(
                    case_id,
                    later.id,
                    product_id=wrong_product,
                    amount=Decimal("0"),
                    currency="CNY",
                    source="赠送",
                    checked_at=OBSERVED,
                )
        with pytest.raises(RepositoryError):
            await evidence.reuse(
                case_id, later.id, source_evidence_id=note.id, product_id=same_name.id
            )
        with pytest.raises(RepositoryError):
            await evidence.reuse(case_id, later.id, source_evidence_id=note.id)
        assert await evidence.list(case_id, later.id) == []


@pytest.mark.parametrize("interrupted", [RunStatus.PAUSED, RunStatus.STOPPED, RunStatus.FAILED])
async def test_resume_keeps_checkpoint_and_partial_results(
    sessions: Sessions, case_id: UUID, run_id: UUID, interrupted: RunStatus
) -> None:
    async with sessions.begin() as session:
        runs = RunRepository(session)
        await runs.transition(case_id, run_id, status=RunStatus.PARTIAL, result={"已查": "规格"})
        await runs.transition(
            case_id, run_id, status=interrupted, checkpoint={"未完成": ["核价"]}, reason="待补充"
        )
    async with sessions.begin() as session:
        runs = RunRepository(session)
        stopped = await runs.get(case_id, run_id)
        assert (stopped.status, stopped.reason) == (interrupted, "待补充")
        with pytest.raises(RepositoryError):
            await ProductRepository(session).add(case_id, run_id, name="停止期间")
        with pytest.raises(RepositoryError):
            await runs.transition(case_id, run_id, status=RunStatus.COMPLETED, result={})
        resumed = await runs.transition(case_id, run_id, status=RunStatus.RUNNING)
        assert resumed.id == run_id
        assert resumed.result == {"已查": "规格"}
        assert resumed.checkpoint == {"未完成": ["核价"]}
        with pytest.raises(RepositoryError):
            await runs.transition(case_id, run_id, status=RunStatus.COMPLETED)
        await ProductRepository(session).add(case_id, run_id, name="恢复后")
        assert len(await runs.history(case_id)) == 1


async def test_price_evidence_cannot_change_product_or_revision(
    sessions: Sessions, case_id: UUID, run_id: UUID, config_snapshot: ConfigSnapshot
) -> None:
    async with sessions.begin() as session:
        products = ProductRepository(session)
        evidence = EvidenceRepository(session)
        left = await products.add(case_id, run_id, name="甲店")
        right = await products.add(case_id, run_id, name="乙店")
        price = await PriceRepository(session).add(
            case_id,
            run_id,
            product_id=left.id,
            amount=Decimal(0),
            currency="CNY",
            checked_at=OBSERVED,
            source="用户提供",
        )
        for wrong_product in (None, right.id):
            with pytest.raises(RepositoryError):
                await evidence.add(
                    case_id,
                    run_id,
                    source="优惠",
                    observed_at=OBSERVED,
                    product_id=wrong_product,
                    price_id=price.id,
                )
        valid = await evidence.add(
            case_id,
            run_id,
            source="优惠",
            observed_at=OBSERVED,
            product_id=left.id,
            price_id=price.id,
        )
        later = await RunRepository(session).create(case_id, inputs={}, config=config_snapshot)
        copy = await products.reuse(case_id, later.id, source_product_id=left.id)
        with pytest.raises(RepositoryError):
            await evidence.reuse(case_id, later.id, source_evidence_id=valid.id, product_id=copy.id)

    # 直接向 ORM 传入不匹配的商品和报价，数据库层的组合外键同样拒绝。
    with pytest.raises(IntegrityError):
        async with sessions.begin() as session:
            session.add(
                EvidenceRecord(
                    case_id=case_id,
                    run_id=run_id,
                    product_id=right.id,
                    price_id=price.id,
                    source="错配",
                    observed_at=OBSERVED,
                    details={},
                )
            )


async def test_file_authorization_is_checked_again_on_reuse(
    sessions: Sessions, case_id: UUID, run_id: UUID, config_snapshot: ConfigSnapshot
) -> None:
    # 仅建立附件元数据。证据仓储不读取文件内容，更不应持有调用者的授权字符串。
    async with sessions.begin() as session:
        attachment = FileRecord(
            case_id=case_id,
            run_id=run_id,
            scope_hash=scope_digest("测试授权"),
            content_hash="a" * 64,
            byte_length=1,
            expires_at=utcnow() + timedelta(hours=1),
        )
        session.add(attachment)
        await session.flush()
        records = EvidenceRepository(session)
        runs = RunRepository(session)
        other = await CaseRepository(session).create("另一份选购")
        unrelated = await runs.create(other.id, inputs={}, config=config_snapshot)
        later = await runs.create(case_id, inputs={}, config=config_snapshot)
        with pytest.raises(StorageError):
            await records.add(
                other.id,
                unrelated.id,
                source="截图",
                observed_at=OBSERVED,
                file_id=attachment.id,
                scope="测试授权",
            )
        with pytest.raises(RepositoryError):
            await records.add(
                case_id,
                later.id,
                source="截图",
                observed_at=OBSERVED,
                file_id=attachment.id,
                scope="测试授权",
            )
        original = await records.add(
            case_id,
            run_id,
            source="截图",
            observed_at=OBSERVED,
            file_id=attachment.id,
            scope="测试授权",
        )
        with pytest.raises(RepositoryError):
            await records.reuse(case_id, later.id, source_evidence_id=original.id)
        with pytest.raises(StorageError):
            await records.reuse(case_id, later.id, source_evidence_id=original.id, scope="错误授权")
        reused = await records.reuse(
            case_id, later.id, source_evidence_id=original.id, scope="测试授权"
        )
        assert reused.file_id == attachment.id
        attachment.revoked_at = utcnow()
        await session.flush()
        with pytest.raises(StorageError):
            await records.reuse(case_id, later.id, source_evidence_id=original.id, scope="测试授权")
        assert [e.id for e in await records.list(case_id, later.id)] == [reused.id]


@pytest.mark.parametrize("amount", [Decimal("-0.01"), Decimal("NaN"), Decimal("Infinity"), 1.1])
async def test_invalid_amount_is_rejected_before_flush(
    sessions: Sessions, case_id: UUID, run_id: UUID, amount: Any
) -> None:
    async with sessions.begin() as session:
        product = await ProductRepository(session).add(case_id, run_id, name="候选")
        with pytest.raises(RepositoryError, match="Decimal"):
            await PriceRepository(session).add(
                case_id,
                run_id,
                product_id=product.id,
                amount=amount,
                currency="CNY",
                source="测试",
                checked_at=OBSERVED,
            )


async def test_invalid_inputs_and_outer_rollback(
    sessions: Sessions, case_id: UUID, run_id: UUID, config_snapshot: ConfigSnapshot
) -> None:
    async with sessions.begin() as session:
        runs = RunRepository(session)
        with pytest.raises(RepositoryError):
            await runs.create(uuid4(), inputs={}, config=config_snapshot)
        with pytest.raises(RepositoryError) as error:
            await runs.create(case_id, inputs={"私人条件": [float("inf")]}, config=config_snapshot)
        assert "私人条件" not in str(error.value)
        with pytest.raises(RepositoryError):
            await CaseRepository(session).create("   ")
    # 第二步失败后，第一步已经 flush 的候选也必须一起回滚。
    with pytest.raises(RepositoryError, match="时区"):
        async with sessions.begin() as session:
            product = await ProductRepository(session).add(case_id, run_id, name="临时商品")
            await PriceRepository(session).add(
                case_id,
                run_id,
                product_id=product.id,
                amount=Decimal("1.23"),
                currency="CNY",
                source="测试",
                checked_at=OBSERVED.replace(tzinfo=None),
            )
    async with sessions.begin() as session:
        assert await ProductRepository(session).list(case_id, run_id) == []
