"""Alembic 迁移入口，供项目命令行和离线 SQL 审阅共用。"""

from alembic import context

from pickpilot.core.database.registry import metadata


def run_migrations() -> None:
    # 在线连接由应用的异步引擎通过 run_sync 注入，无需在本文件解密或拼接连接串。
    if context.is_offline_mode():
        context.configure(dialect_name="postgresql", target_metadata=metadata(), literal_binds=True)
    else:
        connection = context.config.attributes.get("connection")
        if connection is None:
            raise RuntimeError("请通过 PickPilot 数据库入口显式提供连接")
        context.configure(connection=connection, target_metadata=metadata(), compare_type=True)

    with context.begin_transaction():
        context.run_migrations()


run_migrations()
