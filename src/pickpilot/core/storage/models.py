"""数据库保存权限、归属和校验信息，磁盘只按系统生成的文件编号寻址。"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from pickpilot.core.database.base import Base, UTCDateTime, utcnow


class FileRecord(Base):
    """撤权后保留编号和时间，历史证据仍能说明资料为何不可用。"""

    __tablename__ = "file_records"
    __table_args__ = (
        UniqueConstraint("case_id", "id"),
        ForeignKeyConstraint(["case_id", "run_id"], ["research_runs.case_id", "research_runs.id"]),
        ForeignKeyConstraint(["run_id", "task_id"], ["research_tasks.run_id", "research_tasks.id"]),
        # 组合外键遇到任一 NULL 会跳过检查，必须单独约束“指定任务时必有调研”。
        CheckConstraint("task_id IS NULL OR run_id IS NOT NULL", name="task_needs_run"),
        CheckConstraint("byte_length > 0", name="positive_size"),
        CheckConstraint("expires_at > created_at", name="valid_expiry"),
        Index("ix_files_scope_content", "case_id", "scope_hash", "content_hash"),
        Index("ix_files_cleanup", "deleted_at", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    case_id: Mapped[UUID] = mapped_column(ForeignKey("shopping_cases.id"))
    run_id: Mapped[UUID | None]
    task_id: Mapped[UUID | None]
    scope_hash: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    byte_length: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    # 先在数据库关闭读取，再清理文件。磁盘故障时 revoked_at 仍生效，deleted_at 留空待重试。
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
