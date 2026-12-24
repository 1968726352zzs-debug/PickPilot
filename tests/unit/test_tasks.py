"""M02 离线单元测试。SQLite 验证实际状态迁移，PostgreSQL 方言编译覆盖行锁语法。"""

import asyncio
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import TaskError
from pickpilot.core.models import RunStatus
from pickpilot.core.repositories import RunRepository
from pickpilot.core.tasks import (
    AttemptStatus,
    LeaseLost,
    ResearchTask,
    RetryableError,
    TaskContext,
    TaskLease,
    TaskQueue,
    TaskSettings,
    TaskSpec,
    TaskStatus,
    Worker,
)
from pickpilot.core.tasks.queue import _claim_query

type Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def queue(sessions: Sessions) -> TaskQueue:
    return TaskQueue(
        sessions,
        TaskSettings(
            worker_concurrency=1,
            media_concurrency=1,
            max_retries=2,
            heartbeat_seconds=1,
            poll_seconds=0.05,
            lease_seconds=10,
            task_timeout_seconds=30,
            retry_base_seconds=2,
            retry_max_seconds=3,
            priority_aging_seconds=60,
        ),
    )


async def claim(queue: TaskQueue) -> TaskLease:
    lease = await queue.claim("执行器一")
    assert lease is not None
    return lease


async def expire(sessions: Sessions, lease: TaskLease) -> None:
    # 只拨动持久化的租约，模拟进程消失。单测无需真实等待十秒。
    async with sessions.begin() as session:
        task = await session.get(ResearchTask, lease.task_id)
        assert task is not None
        task.lease_until = utcnow() - timedelta(seconds=1)


def test_postgresql_claim_locks_only_task() -> None:
    query = _claim_query(utcnow(), [False], 60, ["汇总"])
    sql = str(query.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "FOR UPDATE OF research_tasks SKIP LOCKED" in sql
    assert (
        "ORDER BY CAST(research_tasks.priority AS NUMERIC) * 60 - EXTRACT(epoch FROM research_tasks.available_at) DESC"
        in sql
    )


def test_invalid_inputs_do_not_enable_retry_or_break_timing(queue: TaskQueue) -> None:
    with pytest.raises(TaskError):
        TaskSpec(uuid4(), "调研", "  ")
    with pytest.raises(TaskError):
        TaskSpec(uuid4(), "调研", "k", retry_safe=1)  # type: ignore[arg-type]
    upstream = uuid4()
    with pytest.raises(TaskError):
        TaskSpec(uuid4(), "调研", "k", dependencies=(upstream, upstream))
    with pytest.raises(TaskError):
        replace(queue.settings, heartbeat_seconds=queue.settings.lease_seconds)
    with pytest.raises(TaskError):
        replace(queue.settings, retry_max_seconds=1)
    with pytest.raises(TaskError):
        replace(queue.settings, poll_seconds=float("nan"))


@pytest.mark.asyncio
async def test_enqueue_is_atomic_and_idempotency_is_per_run(
    queue: TaskQueue,
    sessions: Sessions,
    run_id: UUID,
    case_id: UUID,
    config_snapshot: ConfigSnapshot,
) -> None:
    spec = TaskSpec(run_id, "核价", "k", input_ref="product-1", retry_safe=True)
    async with sessions() as session:
        rolled_back = await queue.enqueue_in(session, spec)
        await session.rollback()
    with pytest.raises(TaskError, match="不存在"):
        await queue.get(rolled_back)

    async with sessions.begin() as session:
        first = await queue.enqueue_in(session, spec)
        second_run = await RunRepository(session).create(
            case_id, inputs={"预算": 500}, config=config_snapshot
        )
        other = await queue.enqueue_in(session, replace(spec, run_id=second_run.id))

    assert first != other and first == await queue.enqueue(spec)
    for change in (
        replace(spec, input_ref="product-2"),
        replace(spec, paid=True),
        replace(spec, retry_safe=False),
        replace(spec, dependencies=(first,)),
    ):
        with pytest.raises(TaskError, match="幂等键"):
            await queue.enqueue(change)
    for bad in (uuid4(), other):
        with pytest.raises(TaskError, match="父任务"):
            await queue.enqueue(TaskSpec(run_id, "调研", "bad", parent_task_id=bad))
        with pytest.raises(TaskError, match="依赖"):
            await queue.enqueue(TaskSpec(run_id, "调研", "bad", dependencies=(bad,)))


@pytest.mark.asyncio
async def test_shared_dependencies_and_failure_isolation(queue: TaskQueue, run_id: UUID) -> None:
    parent = await queue.enqueue(TaskSpec(run_id, "核价", "p", priority=2, retry_safe=True))
    sibling = await queue.enqueue(TaskSpec(run_id, "规格", "s", parent_task_id=parent))
    spec = TaskSpec(
        run_id, "专家", "a", priority=10, parent_task_id=parent, dependencies=(parent, sibling)
    )
    expert = await queue.enqueue(spec)
    assert await queue.enqueue(replace(spec, dependencies=(sibling, parent))) == expert
    shared = await queue.enqueue(TaskSpec(run_id, "合并", "b", dependencies=(parent,)))
    lease = await claim(queue)
    assert lease.task_id == parent
    await queue.fail(lease)
    # 归属不增加隐性依赖，独立任务仍可完成。
    independent = await claim(queue)
    assert independent.task_id == sibling
    await queue.succeed(independent, "spec-1")
    assert await queue.blocked_by(expert) == {parent: TaskStatus.FAILED}
    assert await queue.claim("另一个进程") is None

    await queue.resume(parent)
    await queue.succeed(await claim(queue))
    assert not await queue.blocked_by(expert)
    dependent = await claim(queue)
    assert dependent.task_id == expert
    await queue.succeed(dependent)
    assert (await claim(queue)).task_id == shared


@pytest.mark.asyncio
async def test_capacity_priority_and_aging(
    queue: TaskQueue, run_id: UUID, sessions: Sessions
) -> None:
    old = await queue.enqueue(TaskSpec(run_id, "普通", "old"))
    urgent = await queue.enqueue(TaskSpec(run_id, "普通", "new", priority=1))
    media = await queue.enqueue(TaskSpec(run_id, "媒体", "clip", media=True))
    async with sessions.begin() as session:
        task = await session.get(ResearchTask, old)
        assert task is not None
        task.available_at = utcnow() - timedelta(seconds=queue.settings.priority_aging_seconds + 5)

    first = await claim(queue)
    assert first.task_id == old
    second_queue = TaskQueue(sessions, queue.settings)
    assert await second_queue.claim("另一个进程", kinds=["普通"]) is None
    clip = await second_queue.claim("另一个进程")
    assert clip is not None and clip.task_id == media
    assert await queue.claim("第三个进程") is None
    await queue.succeed(first)
    assert (await claim(second_queue)).task_id == urgent


@pytest.mark.asyncio
async def test_lease_heartbeat_recovery_and_stale_write(
    queue: TaskQueue, sessions: Sessions, run_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("pickpilot.core.tasks.queue.uniform", lambda low, high: 0)
    task_id = await queue.enqueue(TaskSpec(run_id, "核价", "k", retry_safe=True))
    old = await claim(queue)
    before = (await queue.get(task_id)).lease_until
    await queue.heartbeat(old)
    after = (await queue.get(task_id)).lease_until
    assert before is not None and after is not None and before <= after < old.deadline_at
    with pytest.raises(LeaseLost):
        await queue.heartbeat(replace(old, worker_id="其他"))
    await expire(sessions, old)
    with pytest.raises(LeaseLost):
        await queue.succeed(old, "过期")
    # 重启后第一次领取收回失效租约。同名执行器的新尝试也有不同令牌。
    fresh = await claim(TaskQueue(sessions, queue.settings))
    assert fresh.task_id == old.task_id and fresh.attempt_id != old.attempt_id
    with pytest.raises(LeaseLost):
        await queue.heartbeat(old)
    with pytest.raises(LeaseLost):
        await queue.fail(old, retryable=True)
    with pytest.raises(LeaseLost):
        await queue.succeed(old, "迟到")
    await queue.succeed(fresh, "有效")
    assert (await queue.get(task_id)).result_ref == "有效"
    history = await queue.history(task_id)
    assert [a.status for a in history] == [AttemptStatus.LEASE_EXPIRED, AttemptStatus.SUCCEEDED]
    assert all(a.finished_at for a in history)
    assert await queue.recover_expired() == 0


@pytest.mark.asyncio
async def test_retry_backoff_jitter_cap_and_budget(
    queue: TaskQueue, sessions: Sessions, run_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows: list[tuple[float, float]] = []

    def sample(start: float, end: float) -> float:
        windows.append((start, end))
        return end

    monkeypatch.setattr("pickpilot.core.tasks.queue.uniform", sample)
    task_id = await queue.enqueue(TaskSpec(run_id, "核价", "k", retry_safe=True))
    for count in (1, 2):
        await queue.fail(await claim(queue), retryable=True)
        pending = await queue.get(task_id)
        assert pending.status == TaskStatus.RETRY_WAIT and pending.retry_count == count
        assert await queue.claim("执行器") is None
        async with sessions.begin() as session:
            task = await session.get(ResearchTask, task_id)
            assert task is not None
            task.available_at = utcnow() - timedelta(seconds=1)
    await queue.fail(await claim(queue), retryable=True)
    assert windows == [(0, 2), (0, 3)]
    final = await queue.get(task_id)
    assert final.status == TaskStatus.FAILED and final.attempt_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("safe", "retryable", "limit"), [(False, True, 2), (True, False, 2), (True, True, 0)]
)
async def test_no_automatic_retry_when_ineligible(
    queue: TaskQueue,
    sessions: Sessions,
    run_id: UUID,
    safe: bool,
    retryable: bool,
    limit: int,
) -> None:
    bounded = TaskQueue(sessions, replace(queue.settings, max_retries=limit))
    task_id = await bounded.enqueue(TaskSpec(run_id, "核价", "k", retry_safe=safe))
    await bounded.fail(await claim(bounded), retryable=retryable)
    task = await bounded.get(task_id)
    assert task.status == TaskStatus.FAILED and task.retry_count == 0
    if not safe:
        with pytest.raises(TaskError, match="不能重新投递"):
            await bounded.resume(task_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["失租", "外部故障", "用户停止"])
async def test_paid_dispatch_cannot_be_replayed(
    queue: TaskQueue,
    sessions: Sessions,
    run_id: UUID,
    cause: str,
) -> None:
    spec = TaskSpec(run_id, "付费", "唯一键", paid=True, retry_safe=True)
    task_id = await queue.enqueue(spec)
    downstream = await queue.enqueue(TaskSpec(run_id, "下游", "下游", dependencies=(task_id,)))
    lease = await claim(queue)
    with pytest.raises(TaskError, match="缺少"):
        await queue.succeed(lease, "绕过发送标记")
    await queue.mark_dispatched(lease, "逻辑请求号")
    with pytest.raises(TaskError, match="已有请求"):
        await queue.mark_dispatched(lease, "另一个请求号")
    if cause == "失租":
        await expire(sessions, lease)
        assert await queue.recover_expired() == 1
    elif cause == "外部故障":
        await queue.fail(lease, retryable=True)
    else:
        await queue.stop(task_id)
    assert (await queue.get(task_id)).status == TaskStatus.PENDING_RECONCILIATION
    assert await queue.blocked_by(downstream) == {task_id: TaskStatus.PENDING_RECONCILIATION}
    with pytest.raises(LeaseLost):
        await queue.succeed(lease, "迟到")
    with pytest.raises(TaskError):
        await queue.resume(task_id)
    with pytest.raises(TaskError):
        await queue.abandon(task_id)
    assert await queue.enqueue(spec) == task_id
    assert await queue.claim("执行器") is None
    with pytest.raises(TaskError, match="尝试不一致"):
        await queue.reconcile(task_id, uuid4(), receipt_ref="账本")
    await queue.reconcile(task_id, lease.attempt_id, receipt_ref="账本", result_ref="复用结果")
    assert (await queue.get(task_id)).result_ref == "复用结果"
    assert (await claim(queue)).task_id == downstream
    [attempt] = await queue.history(task_id)
    assert attempt.receipt_ref == "账本" and attempt.reconciled_at and attempt.error_code
    assert attempt.id == lease.attempt_id and attempt.request_id == "逻辑请求号"
    assert attempt.status == AttemptStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_paid_reconciliation_without_result_stays_closed(
    queue: TaskQueue,
    run_id: UUID,
) -> None:
    task_id = await queue.enqueue(TaskSpec(run_id, "付费", "k", paid=True, retry_safe=True))
    lease = await claim(queue)
    await queue.mark_dispatched(lease, "原请求")
    await queue.fail(lease)
    await queue.reconcile(task_id, lease.attempt_id, receipt_ref="已核账")
    assert (await queue.get(task_id)).status == TaskStatus.FAILED
    with pytest.raises(TaskError, match="禁止重放"):
        await queue.resume(task_id)
    with pytest.raises(TaskError):
        await queue.reconcile(task_id, lease.attempt_id, receipt_ref="重复回执")
    assert await queue.claim("执行器") is None


@pytest.mark.asyncio
async def test_pause_resume_and_completion_share_one_transaction(
    queue: TaskQueue,
    sessions: Sessions,
    case_id: UUID,
    run_id: UUID,
) -> None:
    done = await queue.enqueue(TaskSpec(run_id, "调研", "done"))
    await queue.succeed(await claim(queue), "成果")
    manual = await queue.enqueue(TaskSpec(run_id, "调研", "manual"))
    await queue.stop(manual)
    active = await queue.enqueue(TaskSpec(run_id, "调研", "active", retry_safe=True))
    lease = await claim(queue)
    queued = await queue.enqueue(TaskSpec(run_id, "调研", "queued", priority=1))
    async with sessions() as session:
        await RunRepository(session).transition(case_id, run_id, status=RunStatus.PAUSED)
        await session.rollback()
    assert (await queue.get(active)).status == TaskStatus.RUNNING
    async with sessions.begin() as session:
        await RunRepository(session).transition(case_id, run_id, status=RunStatus.STOPPED)
    assert (await queue.get(done)).result_ref == "成果"
    assert (await queue.get(active)).status == TaskStatus.STOPPED
    with pytest.raises(LeaseLost):
        await queue.succeed(lease)
    with pytest.raises(TaskError):
        await queue.resume(manual)
    with pytest.raises(TaskError):
        await queue.enqueue(TaskSpec(run_id, "调研", "停止期间"))
    assert await queue.claim("执行器") is None
    async with sessions.begin() as session:
        await RunRepository(session).transition(case_id, run_id, status=RunStatus.RUNNING)
    assert (await queue.get(manual)).status == TaskStatus.STOPPED
    assert (await queue.get(queued)).status == TaskStatus.QUEUED
    with pytest.raises(TaskError, match="未完成"):
        async with sessions.begin() as session:
            await RunRepository(session).transition(
                case_id, run_id, status=RunStatus.COMPLETED, result={}
            )
    await queue.abandon(manual)
    await queue.succeed(await claim(queue))
    await queue.succeed(await claim(queue))
    async with sessions.begin() as session:
        await RunRepository(session).transition(
            case_id, run_id, status=RunStatus.COMPLETED, result={"依据": "成果"}
        )
    with pytest.raises(TaskError):
        await queue.resume(manual)


@pytest.mark.asyncio
async def test_worker_failure_isolation_and_handler_registration(
    queue: TaskQueue,
    run_id: UUID,
) -> None:
    async def bad(ctx: TaskContext) -> None:
        raise ValueError("不可原样保留的供应商内容")

    async def good(ctx: TaskContext) -> str:
        assert ctx.lease.input_ref == "输入"
        await ctx.mark_dispatched("请求")
        return "回执"

    bad_id = await queue.enqueue(TaskSpec(run_id, "异常", "bad", priority=1, retry_safe=True))
    good_id = await queue.enqueue(TaskSpec(run_id, "付费", "good", paid=True, input_ref="输入"))
    unhandled = await queue.enqueue(TaskSpec(run_id, "未知", "unknown", priority=10))
    worker = Worker(queue, "执行器", {"异常": bad, "付费": good})
    assert await worker.run_once()
    assert await worker.run_once()
    assert not await worker.run_once()
    assert (await queue.get(bad_id)).error_code == "failed"
    assert (await queue.get(unhandled)).status == TaskStatus.QUEUED
    [attempt] = await queue.history(good_id)
    assert attempt.status == AttemptStatus.SUCCEEDED and attempt.receipt_ref == "回执"


@pytest.mark.asyncio
async def test_worker_retry_boundary_is_marked_before_external_request(
    queue: TaskQueue,
    run_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def paid(ctx: TaskContext) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RetryableError("发送前临时异常")
        await ctx.mark_dispatched("逻辑请求号")
        raise RetryableError("回执未收到")

    monkeypatch.setattr("pickpilot.core.tasks.queue.uniform", lambda low, high: 0)
    task_id = await queue.enqueue(TaskSpec(run_id, "付费", "k", paid=True, retry_safe=True))
    worker = Worker(queue, "执行器", {"付费": paid})
    assert await worker.run_once()
    assert (await queue.get(task_id)).status == TaskStatus.RETRY_WAIT
    assert await worker.run_once()
    assert (await queue.get(task_id)).status == TaskStatus.PENDING_RECONCILIATION
    assert not await worker.run_once()
    assert calls == 2


@pytest.mark.asyncio
async def test_worker_heartbeat_timeout_and_cancellation(
    queue: TaskQueue,
    sessions: Sessions,
    run_id: UUID,
) -> None:
    cancelled = asyncio.Event()

    async def stuck(ctx: TaskContext) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    timed = TaskQueue(
        sessions, replace(queue.settings, task_timeout_seconds=0.4, heartbeat_seconds=0.05)
    )
    task_id = await timed.enqueue(TaskSpec(run_id, "超时", "k"))
    worker = Worker(timed, "执行器", {"超时": stuck})
    assert await asyncio.wait_for(worker.run_once(), timeout=5)
    [attempt] = await queue.history(task_id)
    assert cancelled.is_set()
    assert attempt.heartbeat_at > attempt.started_at
    assert attempt.status == AttemptStatus.TIMED_OUT
    assert (await timed.get(task_id)).status == TaskStatus.FAILED


@pytest.mark.asyncio
async def test_worker_run_parallel_lanes_drain_on_stop(
    queue: TaskQueue,
    run_id: UUID,
) -> None:
    stop = asyncio.Event()
    active: set[UUID] = set()

    async def handler(ctx: TaskContext) -> str:
        active.add(ctx.lease.task_id)
        if len(active) == 2:
            stop.set()
        await stop.wait()
        return "成功"

    first = await queue.enqueue(TaskSpec(run_id, "处理", "1", priority=1))
    second = await queue.enqueue(TaskSpec(run_id, "处理", "2", media=True))
    third = await queue.enqueue(TaskSpec(run_id, "处理", "3"))
    worker = Worker(queue, "执行器", {"处理": handler})
    await asyncio.wait_for(worker.run(stop), timeout=5)
    assert active == {first, second}
    assert (await queue.get(first)).status == TaskStatus.SUCCEEDED
    assert (await queue.get(second)).status == TaskStatus.SUCCEEDED
    assert (await queue.get(third)).status == TaskStatus.QUEUED
