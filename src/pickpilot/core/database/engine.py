"""创建应用级连接池。只有显式请求数据库时才向系统凭据管理器取一次连接串。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from asyncpg.exceptions import PostgresError  # type: ignore[import-untyped]
from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from pickpilot.core.config import ProjectConfig
from pickpilot.core.credentials import CredentialManager
from pickpilot.core.exceptions import ConfigError, DatabaseError


@dataclass(frozen=True)
class DatabaseInfo:
    """健康检查只公布库名、当前角色与服务端版本，不把连接 URI 返回给调用端。"""

    database: str
    role: str
    version: str


def _postgres_url(secret: str) -> URL:
    """凭据存放完整 URI。统一选择 asyncpg 驱动，避免配置被误用来加载其他插件。"""
    try:
        url = make_url(secret)
        if (
            url.drivername in {"postgresql", "postgresql+asyncpg"}
            and url.host
            and url.username
            and url.password
            and url.database
        ):
            return url.set(drivername="postgresql+asyncpg")
    except (SQLAlchemyError, TypeError, ValueError):
        # 解析异常经常包含未脱敏的 URI，离开 except 再抛出安全的业务提示。
        pass
    raise DatabaseError("数据库凭据格式有误，请核对 PostgreSQL 地址、库名和登录信息")


def make_engine(config: ProjectConfig, credentials: CredentialManager | None = None) -> AsyncEngine:
    """一个应用进程共享一个引擎，每个并发任务通过工厂单独创建会话。"""
    storage = config.storage
    if not config.credential_refs.database:
        raise ConfigError("请先配置 credential_refs.database")
    if storage.db_pool_size is None or storage.db_timeout_seconds is None:
        raise ConfigError("连接数据库前请配置 storage.db_pool_size 和 storage.db_timeout_seconds")
    provider = credentials or CredentialManager(config.credential_refs.model_dump())
    url = _postgres_url(provider.get("database").get_secret_value())
    try:
        return create_async_engine(
            url,
            pool_size=storage.db_pool_size,
            # 限制为配置的总容量，多个进程同时工作时按进程数规划 PostgreSQL 连接上限。
            max_overflow=0,
            pool_timeout=storage.db_timeout_seconds,
            pool_pre_ping=True,
            connect_args={"timeout": storage.db_timeout_seconds},
            hide_parameters=True,
            echo=False,
        )
    except (SQLAlchemyError, ValueError, TypeError):
        raise DatabaseError("数据库初始化失败，请检查驱动与连接配置") from None


class Database:
    """连接池的生命周期由应用管理，任务只借用会话，避免把活动事务共享给其他协程。"""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        # 提交后保留已加载的普通字段，防止关闭会话后读取主键又触发一次异步查询。
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def check(self) -> DatabaseInfo:
        try:
            async with self.engine.connect() as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT current_database(), current_user, current_setting('server_version')"
                        )
                    )
                ).one()
                return DatabaseInfo(row[0], row[1], row[2])
        except (OSError, PostgresError, SQLAlchemyError, ValueError):
            raise DatabaseError("数据库健康检查失败，请核对服务状态、地址和凭据权限") from None

    async def close(self) -> None:
        await self.engine.dispose()


@asynccontextmanager
async def open_database(
    config: ProjectConfig, credentials: CredentialManager | None = None
) -> AsyncIterator[Database]:
    """用于命令行或应用启动入口。请求处理和 Worker 共用同一个 Database。"""
    db = Database(make_engine(config, credentials))
    try:
        yield db
    finally:
        # 即使应用异常退出也释放连接池，不自动重试可能已经生效的写入。
        await db.close()
