"""仅创建进程内的 OpenTelemetry 追踪。无网络导出器，也不注册全局 Provider。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from uuid import UUID

from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Span, Tracer, set_span_in_context


@dataclass(frozen=True)
class TraceContext:
    run_id: UUID
    task_id: UUID | None
    attempt_id: UUID | None
    call_id: UUID | None
    span: Span
    parent_span_id: str | None

    @property
    def trace_id(self) -> str:
        return format(self.span.get_span_context().trace_id, "032x")

    @property
    def span_id(self) -> str:
        return format(self.span.get_span_context().span_id, "016x")


_current: ContextVar[TraceContext | None] = ContextVar("pickpilot_trace", default=None)


@lru_cache(maxsize=1)
def _local_tracer() -> Tracer:
    provider = TracerProvider(
        resource=Resource({"service.name": "pickpilot"}), shutdown_on_exit=False
    )
    return provider.get_tracer("pickpilot.local")


def current(run_id: UUID) -> TraceContext | None:
    value = _current.get()
    return value if value and value.run_id == run_id else None


def in_worker_task() -> bool:
    """按当前协程识别后台任务，避免误传其他轮的编号时丢失任务身份。"""
    value = _current.get()
    return value is not None and value.task_id is not None


@contextmanager
def span(
    run_id: UUID,
    name: str,
    *,
    task_id: UUID | None = None,
    attempt_id: UUID | None = None,
    call_id: UUID | None = None,
) -> Iterator[TraceContext]:
    """协程继承当前上下文，切换调研时断开父关联，绝不把用户消息放进 span 属性。"""
    parent = current(run_id)
    context = set_span_in_context(parent.span, Context()) if parent else Context()
    # 使用手动结束的 Span，避免 SDK 自动记录含用户请求正文的异常和本地路径。
    handle = _local_tracer().start_span(name, context=context)
    trace = TraceContext(
        run_id,
        task_id or (parent.task_id if parent else None),
        attempt_id or (parent.attempt_id if parent else None),
        call_id,
        handle,
        parent.span_id if parent else None,
    )
    token = _current.set(trace)
    try:
        yield trace
    finally:
        _current.reset(token)
        handle.end()
