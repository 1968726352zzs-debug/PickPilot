"""M03 数据结构。事件可按保留策略清理，费用账本独立保存。"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import JSON, ForeignKey, ForeignKeyConstraint, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from pickpilot.core.database.base import Base, UTCDateTime


class RunStream(Base):
    """一轮调研只有一个序号分配器，同时保存该轮诊断授权的起点和到期时间。"""

    __tablename__ = "run_streams"

    run_id: Mapped[UUID] = mapped_column(ForeignKey("research_runs.id"), primary_key=True)
    last_seq: Mapped[int] = mapped_column(default=0)
    diagnostic_start: Mapped[int | None]
    diagnostic_scope: Mapped[str | None] = mapped_column(String(8))
    diagnostic_until: Mapped[datetime | None] = mapped_column(UTCDateTime())


class RunEvent(Base):
    """同一运行内的 seq 保证稳定回放顺序，调用关联号表达并发事件的因果关系。"""

    __tablename__ = "run_events"
    __table_args__ = (
        UniqueConstraint("run_id", "seq"),
        ForeignKeyConstraint(["run_id", "task_id"], ["research_tasks.run_id", "research_tasks.id"]),
        Index("ix_run_events_call", "run_id", "call_id"),
        Index("ix_run_events_recorded", "recorded_at"),
        Index("ix_run_events_body_expiry", "body_expires_at"),
    )
    id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("run_streams.run_id"))
    seq: Mapped[int]
    kind: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(48))
    task_id: Mapped[UUID | None]
    attempt_id: Mapped[UUID | None] = mapped_column(ForeignKey("task_attempts.id"))
    call_id: Mapped[UUID | None]
    parent_call_id: Mapped[UUID | None]
    trace_id: Mapped[str] = mapped_column(String(32))
    span_id: Mapped[str] = mapped_column(String(16))
    parent_span_id: Mapped[str | None] = mapped_column(String(16))
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime())
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime())
    details: Mapped[dict[str, Any]] = mapped_column(JSON)
    detail_bytes: Mapped[int]
    body: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    body_bytes: Mapped[int]
    body_state: Mapped[str] = mapped_column(String(20))
    body_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
