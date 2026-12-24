"""费用账本独立于事件档案。保留去重标识和金额，不保存请求正文、账户或密钥。"""

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from pickpilot.core.database.base import Base, UTCDateTime, utcnow


class _SQLiteMoney(TypeDecorator[Decimal]):
    """避免 SQLite 的 NUMERIC 亲和性把高精度小数转换为浮点数。"""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> str | None:
        return format(value, "f") if value is not None else None

    def process_result_value(self, value: str | None, dialect: Dialect) -> Decimal | None:
        return Decimal(value) if value is not None else None


_MONEY = Numeric(asdecimal=True).with_variant(_SQLiteMoney(), "sqlite")
_CONFIRMED = text("state = 'confirmed'")


class CallReceipt(Base):
    """每轮调研的一个逻辑请求占一行。仅已核账的原始回执进入实际费用合计。"""

    __tablename__ = "call_receipts"
    __table_args__ = (
        UniqueConstraint("run_id", "request_hash"),
        UniqueConstraint("run_id", "id"),
        ForeignKeyConstraint(
            ["run_id", "duplicate_of"], ["call_receipts.run_id", "call_receipts.id"]
        ),
        # 同一轮中多个逻辑请求引用供应商同一笔扣费，数据库也只允许其中一条为原始回执。
        Index(
            "uq_call_receipts_confirmed_provider",
            "run_id",
            "provider_hash",
            "provider_request_hash",
            unique=True,
            sqlite_where=_CONFIRMED,
            postgresql_where=_CONFIRMED,
        ),
        Index("ix_call_receipts_by_state", "run_id", "state"),
        CheckConstraint("kind IN ('model', 'tool')", name="kind"),
        CheckConstraint("state IN ('pending','confirmed','cached','duplicate')", name="state"),
        CheckConstraint(
            "CAST(estimate AS NUMERIC) >= 0 AND (amount IS NULL OR CAST(amount AS NUMERIC) >= 0)",
            name="valid_amounts",
        ),
        CheckConstraint(
            "(input_tokens IS NULL OR input_tokens >= 0) AND "
            "(output_tokens IS NULL OR output_tokens >= 0)",
            name="valid_tokens",
        ),
        CheckConstraint(
            "(state = 'pending') = (confirmed_at IS NULL) AND "
            "(state = 'duplicate') = (duplicate_of IS NOT NULL) AND "
            "(state IN ('confirmed','cached')) = (amount IS NOT NULL) AND "
            "(duplicate_of IS NULL OR duplicate_of <> id)",
            name="receipt_lifecycle",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("research_runs.id"))
    kind: Mapped[str] = mapped_column(String(12))
    state: Mapped[str] = mapped_column(String(16))
    request_hash: Mapped[str] = mapped_column(String(64))
    provider_hash: Mapped[str] = mapped_column(String(64))
    provider_request_hash: Mapped[str | None] = mapped_column(String(64))
    pricing_version_hash: Mapped[str | None] = mapped_column(String(64))
    currency: Mapped[str] = mapped_column(String(3))
    estimate: Mapped[Decimal] = mapped_column(_MONEY)
    amount: Mapped[Decimal | None] = mapped_column(_MONEY)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    result_ref: Mapped[UUID | None]
    duplicate_of: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
