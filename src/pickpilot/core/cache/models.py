"""共享查询占位、可复用结果和已撤销授权。这里只存摘要键，避免保留原请求参数。"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from pickpilot.core.database.base import Base, UTCDateTime, utcnow


class CacheEntry(Base):
    """一次查询占用一行。id 也充当本次查询的令牌，旧请求无法覆盖下一次刷新。"""

    __tablename__ = "cache_entries"
    __table_args__ = (
        UniqueConstraint("case_id", "scope_hash", "key_hash"),
        ForeignKeyConstraint(["case_id", "file_id"], ["file_records.case_id", "file_records.id"]),
        CheckConstraint("state IN ('pending', 'ready', 'uncertain', 'revoked')", name="state"),
        # 撤权标记占用保留键，不会与 64 位摘要冲突，也不能按普通结果过期清理。
        CheckConstraint("(state = 'revoked') = (key_hash = 'revoked')", name="scope_marker"),
        CheckConstraint(
            "(state = 'ready' AND payload IS NOT NULL AND observed_at IS NOT NULL "
            "AND expires_at IS NOT NULL AND expires_at > observed_at) OR "
            "(state <> 'ready' AND payload IS NULL AND observed_at IS NULL AND expires_at IS NULL)",
            name="complete_result",
        ),
        Index("ix_cache_expiry", "expires_at"),
        Index("ix_cache_file", "file_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    case_id: Mapped[UUID] = mapped_column(ForeignKey("shopping_cases.id"))
    scope_hash: Mapped[str] = mapped_column(String(64))
    key_hash: Mapped[str] = mapped_column(String(64))
    file_id: Mapped[UUID | None]
    state: Mapped[str] = mapped_column(String(16))
    # 这里用 SQL NULL 区分空占位和成功结果，不能将 None 序列化为 JSON 字面量 null。
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    observed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)
