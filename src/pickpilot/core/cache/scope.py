"""同一选购中的授权标识只用一次。重新授权时由上层生成新标识。"""

from hashlib import sha256
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pickpilot.core.database.base import Base
from pickpilot.core.exceptions import StorageError

from .models import CacheEntry


def scope_digest(scope: str) -> str:
    # 标识应由可信调用层按本次授权产生，不能用账号、密钥或用户输入代替。M05 接入权限检查。
    if not isinstance(scope, str) or not scope.strip() or "\x00" in scope:
        raise StorageError("请提供本次选购的有效授权范围")
    return sha256(scope.encode()).hexdigest()


async def lock_case(session: AsyncSession, case_id: UUID) -> None:
    """仅在变更占位、入库和撤权的短事务里加锁，不跨供应商调用或文件传输持有锁。"""
    # 选购行先于首次缓存和上传存在，适合作为并发写入的共同锁点。
    cases = Base.metadata.tables["shopping_cases"]
    if session.get_bind().dialect.name == "sqlite":
        # 离线单测的 SQLite 会忽略 FOR UPDATE。首条语句先取得写锁再读，模拟串行发布。
        await session.execute(cases.update().where(cases.c.id == case_id).values(id=cases.c.id))
    query = select(cases.c.id).where(cases.c.id == case_id).with_for_update()
    if await session.scalar(query) is None:
        raise StorageError("未找到对应的选购记录")


async def is_revoked(session: AsyncSession, case_id: UUID, digest: str) -> bool:
    marker = select(CacheEntry.id).where(
        CacheEntry.case_id == case_id,
        CacheEntry.scope_hash == digest,
        CacheEntry.key_hash == "revoked",
    )
    return await session.scalar(marker) is not None
