"""一轮调研是一份独立快照。这里仅保存当时的事实，不推断报价是否仍有效。"""

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from pickpilot.core.database.base import Base, UTCDateTime, utcnow

# 新品类的输入、规格和公开结论尚未定型。可扩展内容用 JSONB 存快照，
# 所属关系、金额和时间单独建列，不能靠读取 JSON 来防止跨选购串用数据。
_DOCUMENT = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class RunStatus(StrEnum):
    """整轮调研的阶段。单项任务超时或重试由任务队列单独记录。"""

    RUNNING = "running"
    PAUSED = "paused"
    PARTIAL = "partial"
    COMPLETED = "completed"
    STOPPED = "stopped"
    FAILED = "failed"


class _Record(Base):
    __abstract__ = True

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class ShoppingCase(_Record):
    """一次选购的稳定入口。预算、偏好等条件属于某一轮，不能用最新值覆盖历史。"""

    __tablename__ = "shopping_cases"

    title: Mapped[str] = mapped_column(Text)


class ResearchRun(_Record):
    """同一个 run 可暂停恢复。用户改价、切换规格等需要重新产出建议时另开版本。"""

    __tablename__ = "research_runs"
    __table_args__ = (
        UniqueConstraint("case_id", "revision"),
        # UUID 本身已全局唯一。额外的组合唯一键让外键可以同时校验编号和选购归属。
        UniqueConstraint("case_id", "id"),
        ForeignKeyConstraint(
            ["case_id", "parent_run_id"], ["research_runs.case_id", "research_runs.id"]
        ),
        CheckConstraint("revision > 0", name="revision_positive"),
        CheckConstraint("parent_run_id <> id", name="not_own_parent"),
        CheckConstraint("config_version > 0", name="config_version_positive"),
    )

    case_id: Mapped[UUID] = mapped_column(ForeignKey("shopping_cases.id"))
    revision: Mapped[int]
    parent_run_id: Mapped[UUID | None]
    inputs: Mapped[dict[str, Any]] = mapped_column(_DOCUMENT)
    config_version: Mapped[int]
    config_snapshot: Mapped[dict[str, Any]] = mapped_column(_DOCUMENT)
    status: Mapped[RunStatus] = mapped_column(
        Enum(
            RunStatus,
            name="run_status",
            values_callable=lambda cls: [member.value for member in cls],
            native_enum=False,
            create_constraint=True,
        ),
        default=RunStatus.RUNNING,
    )
    checkpoint: Mapped[dict[str, Any] | None] = mapped_column(_DOCUMENT)
    reason: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(_DOCUMENT)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow)


class Product(_Record):
    """本轮选中的一个具体候选。details 可保留型号、店铺、套餐以及尚待确认的规格。"""

    __tablename__ = "products"
    __table_args__ = (
        UniqueConstraint("case_id", "id"),
        UniqueConstraint("case_id", "run_id", "id"),
        ForeignKeyConstraint(["case_id", "run_id"], ["research_runs.case_id", "research_runs.id"]),
        ForeignKeyConstraint(["case_id", "source_product_id"], ["products.case_id", "products.id"]),
        CheckConstraint("source_product_id <> id", name="not_own_source"),
    )

    case_id: Mapped[UUID]
    run_id: Mapped[UUID]
    source_product_id: Mapped[UUID | None]
    name: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(_DOCUMENT)


class PriceSnapshot(_Record):
    """每次核价追加一行。checked_at 是来源的核价时点，与入库时间 created_at 分开。"""

    __tablename__ = "price_snapshots"
    __table_args__ = (
        UniqueConstraint("case_id", "run_id", "product_id", "id"),
        ForeignKeyConstraint(
            ["case_id", "run_id", "product_id"],
            ["products.case_id", "products.run_id", "products.id"],
        ),
        CheckConstraint("amount >= 0", name="amount_nonnegative"),
        Index("ix_price_snapshots_history", "case_id", "run_id", "checked_at"),
    )

    case_id: Mapped[UUID]
    run_id: Mapped[UUID]
    product_id: Mapped[UUID]
    # PostgreSQL 不指定固定小数位，避免不同币种在入库时被统一舍入到分。
    amount: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True))
    currency: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    checked_at: Mapped[datetime] = mapped_column(UTCDateTime())
    valid_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    conditions: Mapped[dict[str, Any]] = mapped_column(_DOCUMENT)


class EvidenceRecord(_Record):
    """只保存可留存的出处、摘要和附件引用。来源去重和证据取舍交给 M08。"""

    __tablename__ = "evidence_records"
    __table_args__ = (
        UniqueConstraint("case_id", "id"),
        ForeignKeyConstraint(["case_id", "run_id"], ["research_runs.case_id", "research_runs.id"]),
        ForeignKeyConstraint(
            ["case_id", "run_id", "product_id"],
            ["products.case_id", "products.run_id", "products.id"],
        ),
        # 复合外键中有 NULL 时数据库可跳过约束。引用报价就必须同时提供对应商品。
        CheckConstraint("price_id IS NULL OR product_id IS NOT NULL", name="price_has_product"),
        ForeignKeyConstraint(
            ["case_id", "run_id", "product_id", "price_id"],
            [
                "price_snapshots.case_id",
                "price_snapshots.run_id",
                "price_snapshots.product_id",
                "price_snapshots.id",
            ],
        ),
        ForeignKeyConstraint(["case_id", "file_id"], ["file_records.case_id", "file_records.id"]),
        ForeignKeyConstraint(
            ["case_id", "source_evidence_id"], ["evidence_records.case_id", "evidence_records.id"]
        ),
        CheckConstraint("source_evidence_id <> id", name="not_own_source"),
        Index("ix_evidence_records_history", "case_id", "run_id", "observed_at"),
    )

    case_id: Mapped[UUID]
    run_id: Mapped[UUID]
    product_id: Mapped[UUID | None]
    price_id: Mapped[UUID | None]
    file_id: Mapped[UUID | None]
    source_evidence_id: Mapped[UUID | None]
    source: Mapped[str] = mapped_column(Text)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    details: Mapped[dict[str, Any]] = mapped_column(_DOCUMENT)
