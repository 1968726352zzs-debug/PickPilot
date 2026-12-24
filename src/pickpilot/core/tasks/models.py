"""持久化队列的三个视图：当前进度、依赖关系和每次执行的历史。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from pickpilot.core.database.base import Base, UTCDateTime, utcnow


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    RETRY_WAIT = "retry_wait"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    STOPPED = "stopped"
    PENDING_RECONCILIATION = "pending_reconciliation"


class AttemptStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    LEASE_EXPIRED = "lease_expired"
    STOPPED = "stopped"
    PENDING_RECONCILIATION = "pending_reconciliation"


class ResearchTask(Base):
    """同一轮调研中的一个逻辑任务。重试和恢复沿用 id，原始输入只保存引用。"""

    __tablename__ = "research_tasks"
    __table_args__ = (
        UniqueConstraint("run_id", "id"),
        UniqueConstraint("run_id", "idempotency_key"),
        # 组合外键在数据库层封住跨轮拼接。父子表示归属，调度先后单独看依赖边。
        ForeignKeyConstraint(
            ["run_id", "parent_task_id"], ["research_tasks.run_id", "research_tasks.id"]
        ),
        CheckConstraint("id <> parent_task_id", name="distinct_parent"),
        CheckConstraint(
            "attempt_count >= 0 AND retry_count >= 0 AND retry_count <= attempt_count",
            name="valid_counts",
        ),
        CheckConstraint(
            "(status = 'running') = (lease_until IS NOT NULL)", name="lease_only_running"
        ),
        Index("ix_tasks_available", "status", "media", "available_at"),
        Index("ix_tasks_expiry", "status", "lease_until"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("research_runs.id"))
    parent_task_id: Mapped[UUID | None]
    kind: Mapped[str]
    idempotency_key: Mapped[str]
    priority: Mapped[int]
    media: Mapped[bool]
    paid: Mapped[bool]
    retry_safe: Mapped[bool]
    input_ref: Mapped[str | None]
    result_ref: Mapped[str | None]

    status: Mapped[TaskStatus] = mapped_column(
        Enum(
            TaskStatus,
            native_enum=False,
            create_constraint=True,
            name="task_status",
            values_callable=lambda items: [s.value for s in items],
        ),
        default=TaskStatus.QUEUED,
    )
    error_code: Mapped[str | None]
    # 区分用户单独停止与整轮停止。恢复整轮时，单独停止的任务仍需用户自行恢复。
    stopped_by_run: Mapped[bool] = mapped_column(default=False)
    attempt_count: Mapped[int] = mapped_column(default=0)
    retry_count: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class TaskDependency(Base):
    """只有全部前置任务成功后才领取。多个下游可复用同一份前置结果。"""

    __tablename__ = "task_dependencies"
    __table_args__ = (
        ForeignKeyConstraint(["run_id", "task_id"], ["research_tasks.run_id", "research_tasks.id"]),
        ForeignKeyConstraint(
            ["run_id", "depends_on_id"], ["research_tasks.run_id", "research_tasks.id"]
        ),
        CheckConstraint("task_id <> depends_on_id", name="distinct_dependency"),
        Index("ix_task_dependencies_upstream", "depends_on_id"),
    )

    run_id: Mapped[UUID]
    task_id: Mapped[UUID] = mapped_column(primary_key=True)
    depends_on_id: Mapped[UUID] = mapped_column(primary_key=True)


class TaskAttempt(Base):
    """每次领取新增一行。id 同时充当不可复用的租约令牌，防止旧执行者迟到回写。"""

    __tablename__ = "task_attempts"
    __table_args__ = (
        UniqueConstraint("task_id", "number"),
        UniqueConstraint("request_id"),
        CheckConstraint("number > 0", name="positive_number"),
        CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)", name="finish_only_terminal"
        ),
        CheckConstraint("(request_id IS NULL) = (dispatched_at IS NULL)", name="dispatch_pair"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    task_id: Mapped[UUID] = mapped_column(ForeignKey("research_tasks.id"))
    number: Mapped[int]
    worker_id: Mapped[str]
    status: Mapped[AttemptStatus] = mapped_column(
        Enum(
            AttemptStatus,
            native_enum=False,
            create_constraint=True,
            name="attempt_status",
            values_callable=lambda items: [s.value for s in items],
        ),
        default=AttemptStatus.RUNNING,
    )
    started_at: Mapped[datetime] = mapped_column(UTCDateTime())
    heartbeat_at: Mapped[datetime] = mapped_column(UTCDateTime())
    deadline_at: Mapped[datetime] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    error_code: Mapped[str | None]

    # 发送前先写我方唯一请求号。崩溃后即使无法确定网络包是否发出，也可据此核账。
    request_id: Mapped[str | None]
    dispatched_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    receipt_ref: Mapped[str | None]
    reconciled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
