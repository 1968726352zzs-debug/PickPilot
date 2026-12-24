"""离线单测使用隔离的 SQLite 文件和虚构商品，绝不读取本机数据库凭据。"""

from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from pickpilot.core.config import ConfigManager, ConfigSnapshot
from pickpilot.core.database.registry import metadata


@pytest.fixture
def config_snapshot() -> ConfigSnapshot:
    # check 只读当前结构，不写入个人配置历史。业务测试使用固定版本号，不依赖本机历史。
    return ConfigSnapshot(1, ConfigManager().check())


@pytest_asyncio.fixture
async def sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    # 每个用例独享临时文件，多个会话可以拥有不同连接，避免内存库共用单一事务。
    url = URL.create("sqlite+aiosqlite", database=str(tmp_path / "unit.sqlite3"))
    engine = create_async_engine(url, hide_parameters=True)

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _record):
        # 默认 SQLite 不强制外键。测试时必须打开，防止意外把跨选购引用判为合法。
        connection.execute("PRAGMA foreign_keys=ON")

    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata().create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def case_id(sessions: async_sessionmaker[AsyncSession]) -> UUID:
    from pickpilot.core.repositories import CaseRepository

    async with sessions.begin() as session:
        case = await CaseRepository(session).create("两款扫地机")
        return case.id


@pytest_asyncio.fixture
async def run_id(
    sessions: async_sessionmaker[AsyncSession], case_id: UUID, config_snapshot: ConfigSnapshot
) -> UUID:
    from pickpilot.core.repositories import RunRepository

    async with sessions.begin() as session:
        run = await RunRepository(session).create(
            case_id, inputs={"需求": "比较地面清洁效果"}, config=config_snapshot
        )
        return run.id
