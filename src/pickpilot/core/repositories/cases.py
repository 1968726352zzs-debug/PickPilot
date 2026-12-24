"""选购记录、调研版本、暂停恢复与历史回看。"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import func, select

from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.exceptions import RepositoryError
from pickpilot.core.models import (
    EvidenceRecord,
    PriceSnapshot,
    Product,
    ResearchRun,
    RunStatus,
    ShoppingCase,
)
from pickpilot.core.observability.events import append_event
from pickpilot.core.observability.privacy import redact
from pickpilot.core.repositories._shared import WRITABLE, Repository, document, require_ids, text
from pickpilot.core.repositories.records import (
    EvidenceRepository,
    PriceRepository,
    ProductRepository,
)


@dataclass(frozen=True)
class RunSnapshot:
    """以运行编号为边界一次取回推荐和依据，不拼入同一商品在其他版本里的新报价。"""

    run: ResearchRun
    products: list[Product]
    prices: list[PriceSnapshot]
    evidence: list[EvidenceRecord]


class CaseRepository(Repository):
    async def create(self, title: str) -> ShoppingCase:
        return await self._save(ShoppingCase(title=text(title)))

    async def get(self, case_id: UUID, *, for_update: bool = False) -> ShoppingCase:
        require_ids(case_id)
        query = select(ShoppingCase).where(ShoppingCase.id == case_id)
        if for_update:
            query = query.with_for_update()
        case = await self.session.scalar(query)
        if case is None:
            raise RepositoryError("找不到这次选购")
        return case

    async def list(self) -> list[ShoppingCase]:
        query = select(ShoppingCase).order_by(ShoppingCase.created_at.desc(), ShoppingCase.id)
        return list(await self.session.scalars(query))


class RunRepository(Repository):
    async def create(
        self,
        case_id: UUID,
        *,
        inputs: dict[str, Any],
        config: ConfigSnapshot,
        parent_run_id: UUID | None = None,
    ) -> ResearchRun:
        """分配选购内递增的版本号。显式记录从哪一轮继续，不默认继承价格或结论。"""
        if not isinstance(config, ConfigSnapshot) or config.version < 1:
            raise RepositoryError("请传入已加载的项目配置快照")
        # PostgreSQL 默认读已提交。先锁同一条选购记录，再查最大版本，两个并发请求
        # 才不会同时拿到同一个序号。不同选购各自加锁，唯一约束负责最后一道校验。
        await CaseRepository(self.session).get(case_id, for_update=True)
        if parent_run_id is not None:
            await self.get(case_id, parent_run_id)
        last = await self.session.scalar(
            select(func.max(ResearchRun.revision)).where(ResearchRun.case_id == case_id)
        )
        run = await self._save(
            ResearchRun(
                case_id=case_id,
                revision=(last or 0) + 1,
                parent_run_id=parent_run_id,
                inputs=document(inputs),
                config_version=config.version,
                # 仅存 M01 对外提供的脱敏结构。完整配置含系统凭据别名和本机路径。
                config_snapshot=config.redacted(),
            )
        )
        await append_event(
            self.session,
            run.id,
            "run.started",
            run.status.value,
            details={
                "config_version": run.config_version,
                "revision": run.revision,
                "parent_run_id": parent_run_id,
            },
        )
        return run

    async def get(self, case_id: UUID, run_id: UUID, *, for_update: bool = False) -> ResearchRun:
        return await self._run(case_id, run_id, for_update=for_update)

    async def history(self, case_id: UUID) -> list[ResearchRun]:
        require_ids(case_id)
        query = (
            select(ResearchRun).where(ResearchRun.case_id == case_id).order_by(ResearchRun.revision)
        )
        return list(await self.session.scalars(query.execution_options(populate_existing=True)))

    async def snapshot(self, case_id: UUID, run_id: UUID) -> RunSnapshot:
        # 调研进行中也可查看部分结果。加锁后连续几次查询才能看到同一批资料。
        run = await self.get(case_id, run_id, for_update=True)
        return RunSnapshot(
            run=run,
            products=await ProductRepository(self.session).list(case_id, run_id),
            prices=await PriceRepository(self.session).list(case_id, run_id),
            evidence=await EvidenceRepository(self.session).list(case_id, run_id),
        )

    async def transition(
        self,
        case_id: UUID,
        run_id: UUID,
        *,
        status: RunStatus,
        checkpoint: dict[str, Any] | None = None,
        reason: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> ResearchRun:
        """在同一事务变更整轮状态和任务队列。恢复沿用运行编号、配置与已有成果。"""
        # 队列也需要导入业务模型。延迟导入操作函数，单独导入模型时无需加载执行器。
        from pickpilot.core.tasks import assert_run_done_in, resume_run_in, stop_run_in

        run = await self.get(case_id, run_id, for_update=True)
        if not isinstance(status, RunStatus) or status == run.status:
            raise RepositoryError("请指定有效且不同于当前阶段的调研状态")
        if run.status == RunStatus.COMPLETED:
            raise RepositoryError("已完成的调研只能回看，修改条件时请创建新版本")
        if run.status not in WRITABLE and status != RunStatus.RUNNING:
            raise RepositoryError("请先恢复这轮调研")
        if status == RunStatus.COMPLETED and result is None:
            raise RepositoryError("完成调研时请明确提供本轮结果")
        if result is not None and status not in {RunStatus.PARTIAL, RunStatus.COMPLETED}:
            raise RepositoryError("仅在产生部分结果或完成调研时保存结论")

        # 先验证参数，再改变队列。省略检查点表示沿用，传入空对象才是主动清空。
        next_checkpoint = redact(document(checkpoint)) if checkpoint is not None else run.checkpoint
        next_result = document(result) if result is not None else run.result
        next_reason = text(reason) if reason is not None else None
        if status == RunStatus.COMPLETED:
            await assert_run_done_in(self.session, run_id)
        elif status not in WRITABLE:
            await stop_run_in(self.session, run_id)
        elif run.status not in WRITABLE:
            await resume_run_in(self.session, run_id)
        run.status = status
        run.checkpoint = next_checkpoint
        run.reason = next_reason
        run.result = next_result
        await self.session.flush()
        # 用户原话和调研结果由业务表保管，时间线只引用关键状态和证据编号。
        await append_event(
            self.session,
            run.id,
            "run.transition",
            status.value,
            details={
                "checkpoint_present": bool(next_checkpoint),
                "config_version": run.config_version,
            },
        )
        return run
