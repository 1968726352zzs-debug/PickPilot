"""协作式 asyncio Worker。由调用方提供处理器，队列不接触供应商或模型凭据。"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import TaskError
from pickpilot.core.observability.runtime import RuntimeLog
from pickpilot.core.observability.tracing import current, span

from .contracts import LeaseLost, RetryableError, TaskLease, require_text
from .queue import TaskQueue


@dataclass(frozen=True)
class TaskContext:
    """处理器通过 lease 读取运行、任务、尝试及输入引用。每次付费发送都要先持久化。"""

    lease: TaskLease
    _queue: TaskQueue

    async def mark_dispatched(self, request_id: str) -> None:
        await self._queue.mark_dispatched(self.lease, request_id)


type Handler = Callable[[TaskContext], Awaitable[str | None]]


class Worker:
    def __init__(
        self,
        queue: TaskQueue,
        worker_id: str,
        handlers: Mapping[str, Handler],
        *,
        runtime: RuntimeLog | None = None,
    ) -> None:
        self.runtime = runtime
        require_text(worker_id)
        if not handlers:
            raise TaskError("后台进程尚未注册任务处理器")
        for kind, handler in handlers.items():
            require_text(kind)
            if not callable(handler):
                raise TaskError("任务处理器不可调用")
        self.queue = queue
        self.worker_id = worker_id
        self.handlers = dict(handlers)

    async def _invoke(self, lease: TaskLease) -> str | None:
        return await self.handlers[lease.kind](TaskContext(lease, self.queue))

    async def _report(self, lease: TaskLease, status: str, error: Exception | None = None) -> None:
        # 同一个执行尝试在运行日志和调研档案中使用一致的编号，异常正文由日志组件隔离。
        ctx = current(lease.run_id)
        if self.runtime and ctx:
            await asyncio.to_thread(
                self.runtime.emit,
                "ERROR" if error else "INFO",
                "task.execute",
                module="worker",
                status=status,
                error=error,
                worker_id=self.worker_id,
                run_id=lease.run_id,
                task_id=lease.task_id,
                attempt_id=lease.attempt_id,
                trace_id=ctx.trace_id,
                span_id=ctx.span_id,
            )

    async def _execute(self, lease: TaskLease) -> None:
        with span(lease.run_id, "task.execute", task_id=lease.task_id, attempt_id=lease.attempt_id):
            await self._execute_traced(lease)

    async def _execute_traced(self, lease: TaskLease) -> None:
        """后台等待时定期续租，停止或失租后取消本地工作，不再尝试提交旧结果。"""
        try:
            await self._execute_current(lease)
        except LeaseLost:
            # 可能是主动停止，也可能是租约或执行时限到期。恢复只锁失效的行。
            await self.queue.recover_expired()

    async def _execute_current(self, lease: TaskLease) -> None:
        remaining = (lease.deadline_at - utcnow()).total_seconds()
        if remaining <= 0:
            await self.queue.recover_expired()
            return
        operation = asyncio.create_task(self._invoke(lease))
        try:
            # 事件循环计时器可能提前唤醒。用与租约相同的 UTC 时钟复核截止点，
            # 避免处理器已被取消，但回收事务仍把它判断为运行中。
            while not operation.done():
                remaining = (lease.deadline_at - utcnow()).total_seconds()
                if remaining <= 0:
                    operation.cancel()
                    await self.queue.recover_expired()
                    return
                await asyncio.wait(
                    {operation}, timeout=min(remaining, self.queue.settings.heartbeat_seconds)
                )
                if not operation.done() and utcnow() < lease.deadline_at:
                    await self.queue.heartbeat(lease)

            if operation.cancelled():
                await self.queue.fail(lease, retryable=True)
                return
            try:
                result = operation.result()
            except RetryableError as exc:
                await self.queue.fail(lease, retryable=True)
                await self._report(lease, "retryable_error", exc)
            except Exception as exc:
                # 处理器异常只影响当前分支。避免把带签名链接、请求正文等原始错误写入数据库。
                await self.queue.fail(lease)
                await self._report(lease, "failed", exc)
            else:
                # 付费回执缺失或引用无效同样属于当前任务失败，已有发送记录时自动转待核账。
                try:
                    await self.queue.succeed(lease, result)
                except LeaseLost:
                    raise
                except TaskError as exc:
                    await self.queue.fail(lease)
                    await self._report(lease, "invalid_result", exc)
                else:
                    await self._report(lease, "succeeded")
        finally:
            # 外层被强制取消时，租约交给队列过期回收。处理器必须配合取消，禁止私自派生付费工作。
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)

    async def _claim(self) -> TaskLease | None:
        return await self.queue.claim(self.worker_id, kinds=tuple(self.handlers))

    async def run_once(self) -> bool:
        """仅尝试领取一次，返回是否领取到任务。任务是否成功请查询队列状态。"""
        lease = await self._claim()
        if lease is None:
            return False
        await self._execute(lease)
        return True

    async def run(self, stop: asyncio.Event) -> None:
        """停止信号到达后停止领取、等待在途任务结束。主动中断业务请使用队列停止接口。"""
        settings = self.queue.settings
        capacity = settings.worker_concurrency + settings.media_concurrency
        active: set[asyncio.Task[None]] = set()
        async with asyncio.TaskGroup() as group:
            while not stop.is_set():
                if len(active) < capacity:
                    lease = await self._claim()
                    if lease is not None:
                        task = group.create_task(self._execute(lease))
                        active.add(task)
                        task.add_done_callback(active.discard)
                        continue
                # 无可执行任务或所有名额已满时休眠，停止信号会立即唤醒循环。
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.poll_seconds)
                except TimeoutError:
                    pass
