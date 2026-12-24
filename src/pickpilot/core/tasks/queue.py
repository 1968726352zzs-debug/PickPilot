"""PostgreSQL 任务队列。每次领取、续租或回写都使用独立短事务，外部 IO 在事务外执行。"""

from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from random import uniform
from uuid import UUID, uuid4

from sqlalchemy import Numeric, Select, cast, extract, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import TaskError
from pickpilot.core.models import ResearchRun, RunStatus

from .contracts import TaskLease, TaskSettings, TaskSpec, require_text
from .models import AttemptStatus, ResearchTask, TaskAttempt, TaskDependency, TaskStatus
from .transitions import (
    CLAIMABLE,
    active_attempt,
    finish_attempt,
    latest_attempt,
    lock_task,
    record_task,
    resume_task,
    stop_task_in,
)

_ACTIVE_RUNS = (RunStatus.RUNNING, RunStatus.PARTIAL)


async def _lock_active_run(session: AsyncSession, run_id: UUID) -> None:
    status = await session.scalar(
        select(ResearchRun.status).where(ResearchRun.id == run_id).with_for_update()
    )
    if status not in _ACTIVE_RUNS:
        raise TaskError("运行不存在或当前状态不允许安排任务")


def _claim_query(
    now: datetime,
    media: Collection[bool],
    aging: float,
    kinds: Collection[str] | None,
) -> Select[tuple[ResearchTask]]:
    upstream = aliased(ResearchTask)
    blocked = (
        select(TaskDependency.task_id)
        .join(upstream, upstream.id == TaskDependency.depends_on_id)
        .where(TaskDependency.task_id == ResearchTask.id, upstream.status != TaskStatus.SUCCEEDED)
        .exists()
    )
    # 有效优先级 = 原优先级 + 已等待秒数 / 每级老化秒数。排序时去掉对所有行相同的当前时间。
    # 例如优先级低一级的任务多等一个老化周期，就能排在刚入队的高一级任务之前。
    # PostgreSQL 用 NUMERIC 计算，较大的优先级与秒数相乘时仍能保留微秒级先后。
    rank = cast(ResearchTask.priority, Numeric) * Decimal(str(aging)) - extract(
        "epoch", ResearchTask.available_at
    )
    query = (
        select(ResearchTask)
        .join(ResearchRun, ResearchRun.id == ResearchTask.run_id)
        .where(
            ResearchRun.status.in_(_ACTIVE_RUNS),
            ResearchTask.status.in_(CLAIMABLE),
            ResearchTask.available_at <= now,
            ResearchTask.media.in_(media),
            ~blocked,
        )
    )
    if kinds is not None:
        query = query.where(ResearchTask.kind.in_(kinds))
    # 只锁准备执行的那一行。若正在停止或处理另一项，就从其余已就绪任务继续挑选。
    return (
        query.order_by(
            rank.desc(), ResearchTask.available_at, ResearchTask.created_at, ResearchTask.id
        )
        .limit(1)
        .with_for_update(of=ResearchTask, skip_locked=True)
    )


class TaskQueue:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], settings: TaskSettings) -> None:
        self._sessions = sessions
        self.settings = settings

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        # 驱动报错可能带查询参数。对外只报告安全错误，数据库失败时绝不继续派发付费请求。
        try:
            async with self._sessions.begin() as session:
                yield session
        except SQLAlchemyError:
            raise TaskError("任务事务失败，请核对数据库和任务状态") from None

    async def enqueue(self, spec: TaskSpec) -> UUID:
        async with self._transaction() as session:
            return await self.enqueue_in(session, spec)

    async def enqueue_in(self, session: AsyncSession, spec: TaskSpec) -> UUID:
        """与业务记录同事务入队。调用方负责提交或回滚，未提交的任务对其他进程不可见。"""
        await session.flush()
        # 同一轮的入队和停止共用运行行锁。并发重发在前一个提交后读取其结果，唯一键二次兜底。
        await _lock_active_run(session, spec.run_id)
        existing = await session.scalar(
            select(ResearchTask).where(
                ResearchTask.run_id == spec.run_id,
                ResearchTask.idempotency_key == spec.idempotency_key,
            )
        )
        if existing is not None:
            dependencies = await session.scalars(
                select(TaskDependency.depends_on_id).where(TaskDependency.task_id == existing.id)
            )
            if (
                existing.kind != spec.kind
                or existing.input_ref != spec.input_ref
                or existing.priority != spec.priority
                or existing.parent_task_id != spec.parent_task_id
                or existing.retry_safe != spec.retry_safe
                or existing.media != spec.media
                or existing.paid != spec.paid
                or set(dependencies) != set(spec.dependencies)
            ):
                raise TaskError("幂等键已经绑定到不同的任务")
            return existing.id

        # 只允许新任务指向已经存在的同轮任务，且入队后不修改边。按创建顺序天然无环。
        references = set(spec.dependencies)
        if spec.parent_task_id is not None:
            references.add(spec.parent_task_id)
        if references:
            valid = await session.scalars(
                select(ResearchTask.id).where(
                    ResearchTask.id.in_(references), ResearchTask.run_id == spec.run_id
                )
            )
            if set(valid) != references:
                raise TaskError("父任务或依赖不存在，或不属于本轮调研")

        task = ResearchTask(
            run_id=spec.run_id,
            idempotency_key=spec.idempotency_key,
            kind=spec.kind,
            priority=spec.priority,
            parent_task_id=spec.parent_task_id,
            media=spec.media,
            paid=spec.paid,
            retry_safe=spec.retry_safe,
            input_ref=spec.input_ref,
        )
        session.add(task)
        # 先取得主键并写入节点，再建边。任意一步失败均由外层事务整体回滚。
        await session.flush()
        session.add_all(
            TaskDependency(run_id=spec.run_id, task_id=task.id, depends_on_id=dep)
            for dep in spec.dependencies
        )
        await session.flush()
        await record_task(session, task, "enqueued", dependencies=tuple(spec.dependencies))
        return task.id

    async def get(self, task_id: UUID) -> ResearchTask:
        async with self._transaction() as session:
            task = await session.get(ResearchTask, task_id)
            if task is None:
                raise TaskError("任务不存在")
            session.expunge(task)
            return task

    async def history(self, task_id: UUID) -> list[TaskAttempt]:
        """按实际执行顺序查回尝试、请求号及回执，便于定位中断点并选择正确的核账编号。"""
        async with self._transaction() as session:
            rows = await session.scalars(
                select(TaskAttempt)
                .where(TaskAttempt.task_id == task_id)
                .order_by(TaskAttempt.number)
            )
            attempts = list(rows)
            # 会话退出即关闭，显式分离后即使调用方开启提交过期，也能安全读取历史快照。
            for attempt in attempts:
                session.expunge(attempt)
            return attempts

    async def blocked_by(self, task_id: UUID) -> dict[UUID, TaskStatus]:
        """查询阻塞来源。失败或待核账只阻塞真实依赖方，前置恢复成功后无需重建下游。"""
        async with self._transaction() as session:
            rows = await session.execute(
                select(ResearchTask.id, ResearchTask.status)
                .join(TaskDependency, TaskDependency.depends_on_id == ResearchTask.id)
                .where(
                    TaskDependency.task_id == task_id, ResearchTask.status != TaskStatus.SUCCEEDED
                )
            )
            return {key: status for key, status in rows}

    async def claim(
        self,
        worker_id: str,
        *,
        kinds: Collection[str] | None = None,
    ) -> TaskLease | None:
        """领取一个任务。并发配额跨进程生效，普通调研与媒体分别计数。"""
        require_text(worker_id)
        async with self._transaction() as session:
            if session.get_bind().dialect.name == "postgresql":
                # 仅锁住“查余量 → 占用名额”的短事务，避免两个进程同时看到最后一个空位。
                # 事务提交后自动释放。执行、续租、结果回写都不占用该锁。
                await session.execute(
                    select(func.pg_advisory_xact_lock(func.hashtext("pickpilot.task_capacity")))
                )
            await self._recover_one(session, utcnow())
            counts = await session.execute(
                select(ResearchTask.media, func.count())
                .where(ResearchTask.status == TaskStatus.RUNNING)
                .group_by(ResearchTask.media)
            )
            used = {key: count for key, count in counts}
            limits = {
                False: self.settings.worker_concurrency,
                True: self.settings.media_concurrency,
            }
            available = [key for key, limit in limits.items() if used.get(key, 0) < limit]
            if not available:
                return None
            now = utcnow()
            task = await session.scalar(
                _claim_query(now, available, self.settings.priority_aging_seconds, kinds)
            )
            if task is None:
                return None
            deadline = now + timedelta(seconds=self.settings.task_timeout_seconds)
            task.status = TaskStatus.RUNNING
            task.lease_until = min(now + timedelta(seconds=self.settings.lease_seconds), deadline)
            task.attempt_count += 1
            task.error_code = None
            attempt_id = uuid4()
            attempt = TaskAttempt(
                id=attempt_id,
                task_id=task.id,
                number=task.attempt_count,
                worker_id=worker_id,
                started_at=now,
                heartbeat_at=now,
                deadline_at=deadline,
            )
            session.add(attempt)
            await session.flush()
            await record_task(session, task, "claimed", attempt)
            return TaskLease(
                task.id,
                attempt_id,
                task.run_id,
                worker_id,
                task.kind,
                task.input_ref,
                task.paid,
                deadline,
            )

    async def heartbeat(self, lease: TaskLease) -> None:
        async with self._transaction() as session:
            task, attempt, now = await active_attempt(session, lease)
            task.lease_until = min(
                now + timedelta(seconds=self.settings.lease_seconds), attempt.deadline_at
            )
            attempt.heartbeat_at = now

    async def mark_dispatched(self, lease: TaskLease, request_id: str) -> None:
        """付费请求发出前必须等待本方法提交成功。每次尝试最多发一个请求，重入直接拒绝。"""
        require_text(request_id)
        async with self._transaction() as session:
            task, attempt, now = await active_attempt(session, lease)
            if not task.paid or attempt.request_id is not None or attempt.receipt_ref is not None:
                raise TaskError("任务未声明付费或已有请求发出记录")
            attempt.request_id = request_id
            attempt.dispatched_at = now
            await record_task(session, task, "dispatched", attempt)

    async def succeed(self, lease: TaskLease, result_ref: str | None = None) -> None:
        """付费任务的结果引用必须能定位已持久化的回执。只有结果与状态同时确认才算成功。"""
        if result_ref is not None:
            require_text(result_ref)
        async with self._transaction() as session:
            task, attempt, now = await active_attempt(session, lease)
            if task.paid:
                # 复用已核账结果或缓存时没有二次发送，必须交还网关绑定的原回执号。
                reused = attempt.receipt_ref is not None and attempt.receipt_ref == result_ref
                if result_ref is None or (attempt.request_id is None and not reused):
                    raise TaskError("付费任务缺少请求标识或结果回执")
                attempt.receipt_ref = result_ref
            task.result_ref = result_ref
            finish_attempt(task, attempt, now, AttemptStatus.SUCCEEDED)
            await record_task(session, task, "succeeded", attempt)

    def _fail_attempt(
        self,
        task: ResearchTask,
        attempt: TaskAttempt,
        now: datetime,
        state: AttemptStatus,
        *,
        retryable: bool,
    ) -> None:
        finish_attempt(task, attempt, now, state, state.value)
        if (
            task.status != TaskStatus.FAILED
            or not retryable
            or not task.retry_safe
            or task.retry_count >= self.settings.max_retries
        ):
            return
        # 全抖动指数退避。每次失败只计算一个随机时间并持久化，重启时沿用原值。
        ceiling = self.settings.retry_base_seconds
        for _ in range(task.retry_count):
            if ceiling >= self.settings.retry_max_seconds:
                break
            ceiling *= 2
        delay = uniform(0, min(ceiling, self.settings.retry_max_seconds))
        task.available_at = now + timedelta(seconds=delay)
        task.retry_count += 1
        task.status = TaskStatus.RETRY_WAIT

    async def fail(self, lease: TaskLease, *, retryable: bool = False) -> None:
        async with self._transaction() as session:
            task, attempt, now = await active_attempt(session, lease)
            self._fail_attempt(task, attempt, now, AttemptStatus.FAILED, retryable=retryable)
            await record_task(session, task, "failed", attempt)

    async def _recover_one(self, session: AsyncSession, cutoff: datetime) -> bool:
        # 每轮领取顺便收回一个过期任务，避免大量历史超时把新任务堵在长事务外。
        now = utcnow()
        task = await session.scalar(
            select(ResearchTask)
            .where(ResearchTask.status == TaskStatus.RUNNING, ResearchTask.lease_until <= cutoff)
            .order_by(ResearchTask.lease_until, ResearchTask.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if task is None:
            return False
        attempt = await latest_attempt(session, task)
        # 以实际失效原因区分心跳中断和超时，避免稍后重启时把早已失租的任务误计作执行超时。
        state = (
            AttemptStatus.TIMED_OUT
            if task.lease_until == attempt.deadline_at
            else AttemptStatus.LEASE_EXPIRED
        )
        self._fail_attempt(task, attempt, now, state, retryable=True)
        await record_task(session, task, state.value, attempt)
        return True

    async def recover_expired(self) -> int:
        """进程恢复时可主动清理。只处理调用开始前失效的租约，逐条提交释放行锁。"""
        cutoff = utcnow()
        count = 0
        while True:
            async with self._transaction() as session:
                if not await self._recover_one(session, cutoff):
                    return count
                count += 1

    async def stop(self, task_id: UUID) -> None:
        async with self._transaction() as session:
            await stop_task_in(session, await lock_task(session, task_id), by_run=False)

    async def resume(self, task_id: UUID) -> None:
        async with self._transaction() as session:
            # 与整轮停止保持相同的取锁顺序，防止“先任务后运行”形成死锁。
            run_id = await session.scalar(
                select(ResearchTask.run_id).where(ResearchTask.id == task_id)
            )
            if run_id is None:
                raise TaskError("任务不存在")
            await _lock_active_run(session, run_id)
            task = await lock_task(session, task_id)
            resume_task(task, utcnow())
            await record_task(session, task, "resumed")

    async def abandon(self, task_id: UUID) -> None:
        """确认放弃无法继续的分支，保留失败事实。已发出待核账的请求必须先核账。"""
        async with self._transaction() as session:
            task = await lock_task(session, task_id)
            if task.status not in (*CLAIMABLE, TaskStatus.STOPPED):
                raise TaskError("仅能放弃未领取或已停止的任务")
            task.status = TaskStatus.FAILED
            task.error_code = "abandoned"
            task.stopped_by_run = False
            await record_task(session, task, "abandoned")

    async def reconcile(
        self,
        task_id: UUID,
        attempt_id: UUID,
        *,
        receipt_ref: str,
        result_ref: str | None = None,
    ) -> None:
        """以核账回执结束原尝试。查到有效结果直接复用，缺少结果则标为失败且禁止重放。"""
        require_text(receipt_ref)
        if result_ref is not None:
            require_text(result_ref)
        async with self._transaction() as session:
            task = await lock_task(session, task_id)
            if task.status != TaskStatus.PENDING_RECONCILIATION:
                raise TaskError("当前任务无需核账")
            attempt = await latest_attempt(session, task)
            if attempt.id != attempt_id or attempt.request_id is None:
                raise TaskError("核账回执与请求尝试不一致")
            # 原尝试的中断时间与原因仍留在历史中，另外记录核账发生的时间。
            attempt.receipt_ref = receipt_ref
            attempt.reconciled_at = utcnow()
            attempt.status = AttemptStatus.SUCCEEDED if result_ref else AttemptStatus.FAILED
            task.result_ref = result_ref
            task.status = TaskStatus.SUCCEEDED if result_ref else TaskStatus.FAILED
            task.error_code = None if result_ref else "reconciled_without_result"
            await record_task(session, task, "reconciled", attempt)
