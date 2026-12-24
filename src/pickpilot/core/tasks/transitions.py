"""任务状态迁移。所有写入先锁任务行，再修改它当前的尝试，避免心跳与停止互相覆盖。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import TaskError
from pickpilot.core.observability.events import append_event

from .contracts import LeaseLost, TaskLease
from .models import AttemptStatus, ResearchTask, TaskAttempt, TaskStatus

CLAIMABLE = (TaskStatus.QUEUED, TaskStatus.RETRY_WAIT)
STOPPABLE = (*CLAIMABLE, TaskStatus.RUNNING)


async def lock_task(session: AsyncSession, task_id: UUID) -> ResearchTask:
    task = await session.get(ResearchTask, task_id, with_for_update=True, populate_existing=True)
    if task is None:
        raise TaskError("任务不存在")
    return task


async def latest_attempt(session: AsyncSession, task: ResearchTask) -> TaskAttempt:
    attempt = await session.scalar(
        select(TaskAttempt).where(
            TaskAttempt.task_id == task.id, TaskAttempt.number == task.attempt_count
        )
    )
    if attempt is None:
        raise TaskError("执行尝试记录缺失，请检查任务历史")
    return attempt


async def active_attempt(
    session: AsyncSession, lease: TaskLease
) -> tuple[ResearchTask, TaskAttempt, datetime]:
    task = await lock_task(session, lease.task_id)
    attempt = await latest_attempt(session, task)
    # 取锁后再看时钟，拒绝锁等待期间已过期的租约。相同 worker 重启也要校验尝试编号。
    now = utcnow()
    if (
        task.status != TaskStatus.RUNNING
        or task.lease_until is None
        or task.lease_until <= now
        or attempt.id != lease.attempt_id
        or attempt.worker_id != lease.worker_id
        or attempt.status != AttemptStatus.RUNNING
        or task.run_id != lease.run_id
    ):
        raise LeaseLost("执行租约已失效，请丢弃本次执行结果")
    return task, attempt, now


def finish_attempt(
    task: ResearchTask,
    attempt: TaskAttempt,
    now: datetime,
    state: AttemptStatus,
    error_code: str | None = None,
) -> None:
    """关闭租约与尝试必须在同一事务完成。异常路径只落稳定错误码，不保存异常原文。"""
    task.lease_until = None
    task.error_code = attempt.error_code = error_code
    attempt.finished_at = now
    attempt.status = state
    if state == AttemptStatus.SUCCEEDED:
        task.status = TaskStatus.SUCCEEDED
    elif attempt.request_id is not None:
        # 已跨过发送边界。即使报的是可重试网络错误，也不能断定供应商未执行。
        task.status = TaskStatus.PENDING_RECONCILIATION
        attempt.status = AttemptStatus.PENDING_RECONCILIATION
    elif state == AttemptStatus.STOPPED:
        task.status = TaskStatus.STOPPED
    else:
        task.status = TaskStatus.FAILED


async def record_task(
    session: AsyncSession,
    task: ResearchTask,
    action: str,
    attempt: TaskAttempt | None = None,
    *,
    dependencies: tuple[UUID, ...] = (),
) -> None:
    """只记录状态变化，不按心跳频率写流水。事件与任务同事务，业务回滚时一起撤销。"""
    elapsed = None
    if attempt and attempt.finished_at:
        elapsed = int((attempt.finished_at - attempt.started_at).total_seconds() * 1000)
    await append_event(
        session,
        task.run_id,
        "task." + action,
        task.status.value,
        task_id=task.id,
        attempt_id=attempt.id if attempt else None,
        details={
            "task_kind": task.kind,
            "parent_task_id": task.parent_task_id,
            "media": task.media,
            "paid": task.paid,
            "retry_count": task.retry_count,
            "dependencies": dependencies,
            "error_code": task.error_code,
            "attempt_number": attempt.number if attempt else None,
            "attempt_status": attempt.status.value if attempt else None,
            "worker_id": attempt.worker_id if attempt else None,
            "elapsed_ms": elapsed,
        },
    )


async def stop_task_in(session: AsyncSession, task: ResearchTask, *, by_run: bool) -> None:
    if task.status not in STOPPABLE:
        raise TaskError("当前任务状态不允许停止")
    attempt = None
    if task.status == TaskStatus.RUNNING:
        attempt = await latest_attempt(session, task)
        finish_attempt(task, attempt, utcnow(), AttemptStatus.STOPPED, "stopped")
    else:
        task.status = TaskStatus.STOPPED
    task.stopped_by_run = by_run and task.status == TaskStatus.STOPPED
    await record_task(session, task, "stopped", attempt)


def resume_task(task: ResearchTask, now: datetime) -> None:
    if task.status not in (TaskStatus.STOPPED, TaskStatus.FAILED):
        raise TaskError("仅允许恢复已停止或失败的任务")
    if task.error_code == "reconciled_without_result":
        raise TaskError("该请求已核账，禁止重放原任务")
    if task.attempt_count and not task.retry_safe:
        raise TaskError("已执行的非安全任务不能重新投递")
    # 手动恢复保留尝试历史，也不提前绕过停止前已经计算好的退避时间。
    task.available_at = max(task.available_at, now)
    task.status = TaskStatus.QUEUED
    task.stopped_by_run = False
    task.error_code = None


async def stop_run_in(session: AsyncSession, run_id: UUID) -> None:
    """调用方持有研究运行行锁。按固定顺序锁住未完成项，保留完成、失败和待核账记录。"""
    tasks = await session.scalars(
        select(ResearchTask)
        .where(ResearchTask.run_id == run_id, ResearchTask.status.in_(STOPPABLE))
        .order_by(ResearchTask.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for task in tasks:
        await stop_task_in(session, task, by_run=True)


async def resume_run_in(session: AsyncSession, run_id: UUID) -> None:
    """运行恢复只重新安排因本轮停止而中断的安全工作。其他任务继续保留原状态。"""
    tasks = await session.scalars(
        select(ResearchTask)
        .where(
            ResearchTask.run_id == run_id,
            ResearchTask.status == TaskStatus.STOPPED,
            ResearchTask.stopped_by_run.is_(True),
        )
        .order_by(ResearchTask.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    now = utcnow()
    for task in tasks:
        if task.retry_safe or task.attempt_count == 0:
            resume_task(task, now)
            await record_task(session, task, "resumed")


async def assert_run_done_in(session: AsyncSession, run_id: UUID) -> None:
    """完成前允许存在已明确失败的分支，仍在排队、停止或待核账的分支需要先处理。"""
    unfinished = await session.scalar(
        select(ResearchTask.id)
        .where(
            ResearchTask.run_id == run_id,
            ResearchTask.status.not_in((TaskStatus.SUCCEEDED, TaskStatus.FAILED)),
        )
        .limit(1)
    )
    if unfinished is not None:
        raise TaskError("该轮调研仍有未完成或待核账任务")
