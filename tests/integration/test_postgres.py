"""显式运行的 PostgreSQL 联调。只操作本次新建的随机临时库，默认 pytest 不会触发。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from pickpilot.core.cache import CacheKey, CacheValue
from pickpilot.core.config import ConfigManager, ConfigSnapshot
from pickpilot.core.credentials import CredentialManager
from pickpilot.core.database.base import utcnow
from pickpilot.core.database.engine import Database, _postgres_url
from pickpilot.core.database.migrations import (
    current_revision,
    latest_revision,
    migration_config,
    upgrade,
)
from pickpilot.core.database.registry import metadata
from pickpilot.core.exceptions import StorageError
from pickpilot.core.models import ShoppingCase
from pickpilot.core.observability.events import append_event, timeline
from pickpilot.core.observability.ledger import CostLedger
from pickpilot.core.observability.models import RunEvent
from pickpilot.core.services import ResearchServices
from pickpilot.core.tasks import TaskSpec, TaskStatus


@asynccontextmanager
async def temporary_database(snapshot: ConfigSnapshot, admin_ref: str) -> AsyncIterator[Database]:
    """维护库只负责建库和清理。所有迁移及样本读写均使用普通应用角色。"""
    credentials = CredentialManager(
        {
            "admin": admin_ref,
            "database": snapshot.config.credential_refs.database,
        }
    )
    admin_url = _postgres_url(credentials.get("admin").get_secret_value())
    app_url = _postgres_url(credentials.get("database").get_secret_value())
    # 两条凭据都必须指向本机约定的实例，禁止用其他项目的维护账号跑联调。
    for url, role, database in (
        (admin_url, "postgres", "postgres"),
        (app_url, "pickpilot", "PickPilot"),
    ):
        if (url.host, url.port, url.username, url.database, bool(url.query)) != (
            "127.0.0.1",
            5432,
            role,
            database,
            False,
        ):
            raise RuntimeError("不是预期的本机 PostgreSQL 实例")
    admin = create_async_engine(admin_url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    name = "pickpilot_m03_" + uuid4().hex
    # 名称只来自常量和 UUID。必须确认建库成功后才允许进入清理流程。
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}" OWNER pickpilot TEMPLATE template0'))
        print(f"联调临时库 {name}")
        try:
            engine = create_async_engine(app_url.set(database=name), hide_parameters=True)
            try:
                db = Database(engine)
                assert (await db.check()).database == name
                yield db
            finally:
                await engine.dispose()
        finally:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE "{name}"'))
                assert not await conn.scalar(
                    text("SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname=:name)"),
                    {"name": name},
                )
            print("临时库已清理")
    finally:
        await admin.dispose()


def check_structure(conn: Connection) -> None:
    """不仅核对版本号，还要确保迁移和模型的列、索引、外键一致。"""
    assert set(inspect(conn).get_table_names()) == set(metadata().tables) | {"alembic_version"}
    assert not compare_metadata(MigrationContext.configure(conn), metadata())


def downgrade_all(conn: Connection) -> None:
    config = migration_config()
    config.attributes["connection"] = conn
    command.downgrade(config, "base")


def migrate_previous(conn: Connection) -> None:
    config = migration_config()
    config.attributes["connection"] = conn
    command.upgrade(config, "0001_m02")


async def exercise_migration(engine: AsyncEngine) -> None:
    # 先建一条仅依赖 M02 的虚构记录，验证已有数据库升级至 M03 后的可读性。
    async with engine.begin() as conn:
        await conn.run_sync(migrate_previous)
        await conn.execute(ShoppingCase.__table__.insert().values(title="旧版本样本"))
    await upgrade(engine)
    async with engine.connect() as conn:
        assert await conn.scalar(select(ShoppingCase.title)) == "旧版本样本"
    async with engine.begin() as conn:
        await conn.run_sync(check_structure)
        await conn.run_sync(downgrade_all)
    assert await current_revision(engine) is None
    await upgrade(engine)
    await upgrade(engine)
    assert await current_revision(engine) == latest_revision()
    async with engine.connect() as conn:
        await conn.run_sync(check_structure)


async def exercise_traces(db: Database, services: ResearchServices, run_id: UUID) -> None:
    """并发请求独立提交，模拟多进程写入同一轮。不联系任何真实供应商。"""
    config = services.snapshot.config
    await services.archive.diagnostics(run_id, scope="both", authorized=True)

    async def write(identifier: UUID) -> int:
        async with db.sessions.begin() as session:
            row = await append_event(
                session,
                run_id,
                "model.request",
                "sent",
                event_id=identifier,
                details={"summary": "虚构商品"},
                body={"messages": [{"content": "模拟查价", "api_key": "FAKE_PRIVATE_M03"}]},
                body_allowed=True,
                config=config,
            )
            return row.seq

    identifiers = [uuid4() for _ in range(8)]
    seq = await asyncio.gather(*(write(i) for i in identifiers))
    assert len(set(seq)) == 8 and max(seq) - min(seq) == 7
    assert await write(identifiers[0]) == seq[0]
    async with db.sessions() as session:
        events = await timeline(session, run_id, config)
        assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
        assert all(e["body_state"] == "captured" for e in events[-8:])
        assert "FAKE_PRIVATE_M03" not in str(list(await session.scalars(select(RunEvent.body))))

    # 同一逻辑请求并发到达时只能派发一次。同一供应商回执即使关联两个请求也只计费一次。
    policy = config.budget
    policy.currency = "CNY"
    policy.max_cost_per_run = 1
    policy.max_cost_per_call = 0.5
    policy.pricing_version = "fixture"
    ledger = CostLedger(db.sessions, policy)

    async def reserve(key: str):
        return await ledger.reserve(
            run_id,
            request_id=key,
            provider="fixture",
            authorized=True,
            currency="CNY",
            estimate=Decimal("0.3"),
            pricing_version="fixture",
        )

    receipts = await asyncio.gather(*(reserve("video") for _ in range(6)))
    assert sum(r.dispatch for r in receipts) == 1 and len({r.receipt_id for r in receipts}) == 1
    second = await reserve("other")
    await asyncio.gather(
        *(
            ledger.confirm(
                run_id, r.receipt_id, amount=Decimal("0.21"), provider_request_id="single-charge"
            )
            for r in (receipts[0], second)
        )
    )
    costs = await ledger.summary(run_id)
    assert Decimal(costs["actual"]) == Decimal("0.21") and costs["duplicates"] == 1
    assert costs["pending"] == 0 and costs["charged_calls"] == 1
    exported = await services.archive.export(run_id)
    assert "FAKE_PRIVATE_M03" not in "".join(
        p.read_text(encoding="utf-8") for p in exported.iterdir()
    )
    await services.archive.diagnostics(run_id, scope="off")
    assert not exported.exists()
    async with db.sessions() as session:
        assert not any(await session.scalars(select(RunEvent.body)))
    print("M03 迁移与回滚、8 路并发排序、请求和回执去重、诊断脱敏及撤权通过")


@pytest.mark.asyncio
async def test_postgres_lifecycle(pytestconfig: pytest.Config, tmp_path: Path) -> None:
    admin_ref = pytestconfig.getoption("--pg-admin-ref")
    if not admin_ref:
        pytest.skip("指定测试用维护凭据别名后才能创建本机临时库")
    config = ConfigManager().check()
    # 测试媒体只能落入 pytest 分配的临时目录，不复用真实业务目录。
    config.storage.media_dir = "test-media"
    config.runtime.poll_seconds = 0.05
    config.logging.diagnostic_body_scope = "both"
    snapshot = ConfigSnapshot(1, config)
    async with temporary_database(snapshot, admin_ref) as db:
        await exercise_migration(db.engine)
        services = ResearchServices(db.sessions, snapshot, project_root=tmp_path)
        with pytest.raises(RuntimeError, match="模拟回滚"):
            async with services.transaction() as work:
                failed = await work.cases.create("应整体回滚")
                draft = await work.runs.create(failed.id, inputs={}, config=snapshot)
                await services.tasks.enqueue_in(work.session, TaskSpec(draft.id, "price", "draft"))
                raise RuntimeError("模拟回滚")
        async with db.sessions() as session:
            assert await session.scalar(select(ShoppingCase.id)) is None
        assert await services.tasks.claim("observer") is None

        async with services.transaction() as work:
            case = await work.cases.create("测试选购")
            run = await work.runs.create(case.id, inputs={"用途": "模拟"}, config=snapshot)
            product = await work.products.add(case.id, run.id, name="样品 A")
            price = await work.prices.add(
                case.id,
                run.id,
                product_id=product.id,
                amount=Decimal("999.90"),
                currency="CNY",
                source="模拟商店",
                checked_at=utcnow(),
            )
            await work.evidence.add(
                case.id,
                run.id,
                source="模拟记录",
                observed_at=utcnow(),
                product_id=product.id,
                price_id=price.id,
            )
            spec = TaskSpec(run.id, "price", "test-price", retry_safe=True)
            job_id = await services.tasks.enqueue_in(work.session, spec)

        await exercise_traces(db, services, run.id)

        # 多个连接竞争同一条 PostgreSQL 行，只能发出一份租约。
        queue = services.tasks
        assert await queue.enqueue(spec) == job_id
        claims = await asyncio.gather(*(queue.claim(f"worker-{i}") for i in range(6)))
        winners = [claim for claim in claims if claim]
        assert len(winners) == 1 and winners[0].task_id == job_id
        await queue.succeed(winners[0], "receipt-a")

        # 已付费的调用在回执到达前中断。销毁连接池再构建服务，模拟应用进程重启。
        paid = await queue.enqueue(TaskSpec(run.id, "video", "paid", paid=True, media=True))
        lease = await queue.claim("first")
        assert lease and lease.task_id == paid
        await queue.mark_dispatched(lease, "test-request")
        async with db.engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE research_tasks SET lease_until=now() - interval '1 second' WHERE id=:id"
                ),
                {"id": paid},
            )
        await db.engine.dispose()
        services = ResearchServices(db.sessions, snapshot, project_root=tmp_path)
        queue = services.tasks
        assert await queue.recover_expired() == 1
        assert (await queue.get(paid)).status == TaskStatus.PENDING_RECONCILIATION
        assert await queue.claim("second") is None
        await queue.reconcile(paid, lease.attempt_id, receipt_ref="paid-ok", result_ref="video-ref")
        assert (await queue.get(paid)).status == TaskStatus.SUCCEEDED
        assert (await queue.get(job_id)).result_ref == "receipt-a"

        # 同一份授权下，两个并行调用应共享一份查询及一条回执。
        scope = "test-grant"
        deadline = utcnow() + timedelta(minutes=1)
        file_id = await services.files.save(
            case.id,
            scope=scope,
            content=b"test",
            expires_at=deadline,
            run_id=run.id,
            task_id=paid,
        )
        key = CacheKey(
            case_id=case.id,
            source="fixture",
            variant="A",
            operation="summary",
            scope=scope,
            file_id=file_id,
            params={},
        )
        invocations = 0

        async def load() -> CacheValue:
            nonlocal invocations
            invocations += 1
            await asyncio.sleep(0.1)
            return CacheValue({"sample": True}, utcnow(), deadline)

        results = await asyncio.gather(*(services.cache.get_or_load(key, load) for _ in range(2)))
        assert invocations == 1 and sum(result.hit for result in results) == 1
        await services.files.revoke(case.id, scope=scope)
        with pytest.raises(StorageError):
            await services.files.read(case.id, file_id=file_id, scope=scope)

        async def next_revision() -> int:
            async with services.transaction() as work:
                version = await work.runs.create(
                    case.id, inputs={}, config=snapshot, parent_run_id=run.id
                )
                return version.revision

        assert sorted(await asyncio.gather(next_revision(), next_revision())) == [2, 3]
        async with services.transaction() as work:
            original = await work.runs.snapshot(case.id, run.id)
            assert original.prices[0].amount == Decimal("999.90")
            assert len(original.evidence) == 1
