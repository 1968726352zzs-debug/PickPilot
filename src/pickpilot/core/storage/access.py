"""按授权读取元数据。证据仓库和缓存都在自己的事务中调用这里的检查。"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pickpilot.core.cache.scope import scope_digest
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import StorageError

from .models import FileRecord


async def require_active_file(
    session: AsyncSession, *, case_id: UUID, file_id: UUID, scope: str
) -> FileRecord:
    """即使知道文件编号，也必须同时满足选购归属、来源授权和许可时限。"""
    return await active_record(session, case_id, file_id, scope_digest(scope))


async def active_record(
    session: AsyncSession, case_id: UUID, file_id: UUID, digest: str
) -> FileRecord:
    if not isinstance(file_id, UUID) or not isinstance(case_id, UUID):
        raise StorageError("选购和文件编号必须为 UUID")
    query = select(FileRecord).where(
        FileRecord.id == file_id,
        FileRecord.case_id == case_id,
        FileRecord.scope_hash == digest,
        FileRecord.revoked_at.is_(None),
        FileRecord.deleted_at.is_(None),
    )
    # 同一会话可能已经加载过该行。强制重新取值，防止读取过期前的内存副本。
    row = await session.scalar(query.execution_options(populate_existing=True))
    if row is None or row.expires_at <= utcnow():
        # 对未授权方不区分“不存在”和“已撤权”，避免透露其他选购拥有的资料。
        raise StorageError("文件不可用，请核对选购、授权范围和保留期限")
    return row
