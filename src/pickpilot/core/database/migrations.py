"""Alembic 与应用共用 M01 的凭据入口，不在项目里再维护一份数据库连接配置。"""

from __future__ import annotations

from io import StringIO
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from asyncpg.exceptions import PostgresError  # type: ignore[import-untyped]
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from pickpilot.core.config.loader import PROJECT_ROOT
from pickpilot.core.exceptions import DatabaseError


def migration_config(output: StringIO | None = None) -> Config:
    """迁移脚本随项目分发。固定从本仓库查找，避免工作目录变化时读到其他应用的脚本。"""
    config = Config(output_buffer=output)
    path = Path(PROJECT_ROOT, "migrations").as_posix()
    config.set_main_option("script_location", path.replace("%", "%%"))
    return config


def render_sql() -> str:
    """离线生成完整升级 SQL，供执行前审查。此路径完全不访问数据库和系统凭据。"""
    output = StringIO()
    command.upgrade(migration_config(output), "head", sql=True)
    return output.getvalue()


def latest_revision() -> str | None:
    return ScriptDirectory.from_config(migration_config()).get_current_head()


async def current_revision(engine: AsyncEngine) -> str | None:
    def read(connection: Connection) -> str | None:
        return MigrationContext.configure(connection).get_current_revision()

    async with engine.connect() as connection:
        return await connection.run_sync(read)


async def upgrade(engine: AsyncEngine) -> None:
    """显式升级到最新版本。整个升级使用同一事务，任一 DDL 出错就回滚。"""

    def apply(connection: Connection) -> None:
        config = migration_config()
        config.attributes["connection"] = connection
        command.upgrade(config, "head")

    try:
        async with engine.begin() as connection:
            await connection.run_sync(apply)
    except (OSError, PostgresError, CommandError, SQLAlchemyError):
        raise DatabaseError("迁移失败，请核对数据库权限、当前版本和表结构后再试") from None
