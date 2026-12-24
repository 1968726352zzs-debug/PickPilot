"""所有业务表共享的声明式模型基类与时间约定。导入模型时不创建连接。"""

from datetime import UTC, datetime

from sqlalchemy import DateTime, MetaData
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator


class Base(DeclarativeBase):
    # 约束有稳定名称后，迁移脚本就能准确定位某条外键或索引。复合键用全部列名避免重名。
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
        }
    )


def utcnow() -> datetime:
    """落库统一用带时区的 UTC 时间。展示时再转换到用户时区。"""
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """避免把本地时间误当 UTC，导致优惠、租约或缓存提前或延后失效。"""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.utcoffset() is None:
            raise ValueError("写入时间必须带时区")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        # SQLite 单测不保留时区。上面的写入约束保证了读回的无时区值确实是 UTC。
        if value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
