"""数据库管理命令。普通配置检查和离线 SQL 导出不需要用户已安装 PostgreSQL。"""

from __future__ import annotations

from asyncpg.exceptions import PostgresError  # type: ignore[import-untyped]
from sqlalchemy.exc import SQLAlchemyError

from pickpilot.core.config import ConfigManager
from pickpilot.core.database.engine import open_database
from pickpilot.core.database.migrations import (
    current_revision,
    latest_revision,
    render_sql,
    upgrade,
)
from pickpilot.core.exceptions import DatabaseError


async def database_command(action: str, manager: ConfigManager) -> None:
    if action == "sql":
        print(render_sql(), end="")
        return
    try:
        async with open_database(manager.check()) as db:
            info = await db.check()
            if action == "upgrade":
                await upgrade(db.engine)
            revision = await current_revision(db.engine)
            print(f"数据库 {info.database}　角色 {info.role}　PostgreSQL {info.version}")
            print(f"当前迁移 {revision or '尚未建表'}　目标迁移 {latest_revision()}")
    except (OSError, PostgresError, SQLAlchemyError):
        raise DatabaseError("无法读取数据库版本，请检查登录权限和网络状态") from None
