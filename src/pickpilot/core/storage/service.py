"""获准留存的本地附件。正文不进数据库，不接受外部文件名，也不记录原始路径。"""

import asyncio
import os
import re
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

from filelock import AsyncFileLock
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.cache.models import CacheEntry
from pickpilot.core.cache.scope import is_revoked, lock_case, scope_digest
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import StorageError

from .access import active_record
from .models import FileRecord


@asynccontextmanager
async def _safe_io() -> AsyncIterator[None]:
    # 驱动异常可能包含 SQL 参数，系统异常常包含用户目录。统一收口后再给调用方。
    try:
        yield
    except SQLAlchemyError:
        raise StorageError("文件记录操作失败，请检查数据库和选购、调研、任务的归属") from None
    except (OSError, ValueError, OverflowError):
        raise StorageError("本地文件操作失败，请检查媒体目录、权限和磁盘空间") from None


def _stage(path: Path, content: bytes) -> None:
    # 只创建新文件。临时名和最终名位于同一目录，正式发布时可使用原子重命名。
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _read(path: Path, length: int, expected: str) -> bytes:
    # 记录中的长度先于正文读取检查，防止被替换为大文件、硬链接或管道后仍照单读取。
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != length:
        raise StorageError("文件校验失败，请重新获取已获授权的原资料")
    with path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if not os.path.samestat(info, opened):
            raise StorageError("文件读取期间已被替换")
        data = handle.read(length + 1)
    if len(data) != length or sha256(data).hexdigest() != expected:
        raise StorageError("文件校验失败，请重新获取已获授权的原资料")
    return data


class FileStore:
    """root 是从项目配置解析出的专用本地目录，同一数据库的 worker 使用同一目录。"""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], *, root: Path, retention_days: int
    ) -> None:
        if type(retention_days) is not int or retention_days <= 0:
            raise StorageError("请先配置媒体保留天数")
        if (
            not isinstance(root, Path)
            or not root.is_absolute()
            or root.parent == root
            or root.as_posix().startswith("//")
            or ".." in root.parts
            or any(p.lower() == ".git" or ":" in p for p in root.parts[1:])
        ):
            raise StorageError("请指定项目内的本地媒体目录")
        self.root = root
        self._sessions = sessions
        self._days = retention_days

    def _path(self, name: str) -> Path:
        # name 仅来自内部固定模板和 UUID。每次访问都复核，拒绝目录或文件被换成外部链接。
        path = self.root / name
        if (
            path.parent != self.root
            or path.is_symlink()
            or path.is_junction()
            or self.root.resolve() != self.root
            or path.resolve() != path
        ):
            raise StorageError("媒体目录或文件指向了非预期位置")
        return path

    def _body(self, file_id: UUID) -> Path:
        return self._path(f"pickpilot-{file_id.hex}.bin")

    def _writer_lock(self) -> AsyncFileLock:
        # 数据库负责授权，目录锁仅协调多个本机进程的发布和残留文件清理。
        path = self._path(".pickpilot-media.lock")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return AsyncFileLock(path)

    async def save(
        self,
        case_id: UUID,
        *,
        scope: str,
        content: bytes,
        expires_at: datetime,
        run_id: UUID | None = None,
        task_id: UUID | None = None,
    ) -> UUID:
        """调用方须先确认来源允许存储正文，传入本次授权允许保存的最晚时刻。"""
        if not isinstance(content, bytes) or not content:
            raise StorageError("请提供有效的文件内容")
        if task_id is not None and run_id is None:
            raise StorageError("关联任务时须同时指定调研")
        if (
            not isinstance(expires_at, datetime)
            or expires_at.utcoffset() is None
            or expires_at <= utcnow()
        ):
            raise StorageError("文件许可须有带时区且尚未到期的截止时间")
        async with _safe_io():
            digest = scope_digest(scope)
            checksum = (await asyncio.to_thread(sha256, content)).hexdigest()
            now = utcnow()
            record = FileRecord(
                id=uuid4(),
                case_id=case_id,
                run_id=run_id,
                task_id=task_id,
                scope_hash=digest,
                content_hash=checksum,
                byte_length=len(content),
                created_at=now,
                expires_at=min(expires_at, now + timedelta(days=self._days)),
            )
            async with self._writer_lock():
                existing = await self._find_duplicate(record)
                if existing is not None:
                    # 即便数据库有相同摘要，磁盘也可能被移走或损坏，不能交付一个失效引用。
                    await self.read(case_id, file_id=existing, scope=scope)
                    return existing
                return await self._publish(record, content)

    async def _find_duplicate(self, record: FileRecord) -> UUID | None:
        # 仅在相同的选购、授权和任务归属内去重，不向另一个授权者泄露文件是否存在。
        async with self._sessions.begin() as session:
            await lock_case(session, record.case_id)
            if await is_revoked(session, record.case_id, record.scope_hash):
                raise StorageError("文件授权已撤回")
            if record.expires_at <= utcnow():
                raise StorageError("等待写入期间文件许可已失效")
            existing = await session.scalar(
                select(FileRecord).where(
                    FileRecord.case_id == record.case_id,
                    FileRecord.scope_hash == record.scope_hash,
                    FileRecord.run_id == record.run_id,
                    FileRecord.task_id == record.task_id,
                    FileRecord.content_hash == record.content_hash,
                    FileRecord.expires_at > utcnow(),
                    FileRecord.revoked_at.is_(None),
                    FileRecord.deleted_at.is_(None),
                )
            )
            if existing is None:
                return None
            # 重复上传不能延长原许可。缩短后，旧处理结果也不允许沿用之前的截止时间。
            if existing.expires_at > record.expires_at:
                existing.expires_at = record.expires_at
                await session.execute(
                    update(CacheEntry)
                    .where(
                        CacheEntry.file_id == existing.id,
                        CacheEntry.expires_at > record.expires_at,
                    )
                    .values(expires_at=record.expires_at)
                )
            return existing.id

    async def _publish(self, record: FileRecord, content: bytes) -> UUID:
        file_id = record.id
        temporary = self._path(f".pickpilot-{file_id.hex}.tmp")
        try:
            # 大文件传输时释放数据库连接。取消协程时等待写线程退出，避免清理与写入竞争。
            writer = asyncio.create_task(asyncio.to_thread(_stage, temporary, content))
            try:
                await asyncio.shield(writer)
            except asyncio.CancelledError:
                await writer
                raise
            async with self._sessions.begin() as session:
                await lock_case(session, record.case_id)
                if (
                    await is_revoked(session, record.case_id, record.scope_hash)
                    or record.expires_at <= utcnow()
                ):
                    raise StorageError("写入期间文件许可已失效")
                session.add(record)
                # 先校验组合外键。重命名出错时回滚，读者不会见到尚未发布的编号。
                await session.flush()
                os.replace(temporary, self._body(file_id))
            return file_id
        finally:
            temporary.unlink(missing_ok=True)

    async def read(self, case_id: UUID, *, file_id: UUID, scope: str) -> bytes:
        async with _safe_io():
            digest = scope_digest(scope)
            async with self._sessions() as session:
                row = await active_record(session, case_id, file_id, digest)
                length, expected = row.byte_length, row.content_hash
                path = self._body(row.id)
            content = await asyncio.to_thread(_read, path, length, expected)
            # 读取大文件时可能发生撤权。返回正文前重新确认，不能依赖读取前的快照。
            async with self._sessions() as session:
                await active_record(session, case_id, file_id, digest)
            return content

    async def delete(self, case_id: UUID, *, file_id: UUID, scope: str) -> bool:
        """仅移除指定文件及其派生缓存。同一授权下的其他资料仍可用。"""
        async with _safe_io():
            async with self._sessions.begin() as session:
                await lock_case(session, case_id)
                target = await session.scalar(
                    update(FileRecord)
                    .where(
                        FileRecord.case_id == case_id,
                        FileRecord.id == file_id,
                        FileRecord.scope_hash == scope_digest(scope),
                        FileRecord.deleted_at.is_(None),
                    )
                    .values(revoked_at=utcnow())
                    .returning(FileRecord.id)
                )
                if target is None:
                    return False
                await session.execute(delete(CacheEntry).where(CacheEntry.file_id == target))
            await self._remove([target])
            return True

    async def revoke(self, case_id: UUID, *, scope: str) -> int:
        """撤销整个授权，连同查询占位、结果和附件一起失效。返回本次要清理的附件数。"""
        async with _safe_io():
            digest = scope_digest(scope)
            async with self._sessions.begin() as session:
                await lock_case(session, case_id)
                if not await is_revoked(session, case_id, digest):
                    # 持久化撤权事实，防止恢复后的旧任务再次使用同一标识发起查询或写回。
                    session.add(
                        CacheEntry(
                            case_id=case_id, scope_hash=digest, key_hash="revoked", state="revoked"
                        )
                    )
                await session.execute(
                    delete(CacheEntry).where(
                        CacheEntry.case_id == case_id,
                        CacheEntry.scope_hash == digest,
                        CacheEntry.key_hash != "revoked",
                    )
                )
                ids = list(
                    await session.scalars(
                        update(FileRecord)
                        .where(
                            FileRecord.case_id == case_id,
                            FileRecord.scope_hash == digest,
                            FileRecord.deleted_at.is_(None),
                        )
                        .values(revoked_at=utcnow())
                        .returning(FileRecord.id)
                    )
                )
            await self._remove(ids)
            return len(ids)

    async def cleanup_expired(self) -> int:
        """清理过期资料，重试撤权后的磁盘清理，并回收中断上传留下的本服务文件。"""
        async with _safe_io():
            async with self._sessions.begin() as session:
                ids = list(
                    await session.scalars(
                        select(FileRecord.id).where(
                            FileRecord.deleted_at.is_(None),
                            or_(
                                FileRecord.expires_at <= utcnow(),
                                FileRecord.revoked_at.is_not(None),
                            ),
                        )
                    )
                )
                if ids:
                    await session.execute(delete(CacheEntry).where(CacheEntry.file_id.in_(ids)))
            await self._remove(ids)
            # 若进程在重命名后、事务提交前退出，可能存在无记录的文件。只处理专用名称，
            # 持有发布锁时才核对数据库，避免把另一个进程刚写完的正文当成孤儿。
            async with self._writer_lock():
                async with self._sessions() as session:
                    known = set(await session.scalars(select(FileRecord.id)))
                await asyncio.to_thread(self._remove_orphans, known)
            return len(ids)

    def _remove_orphans(self, known: set[UUID]) -> None:
        for path in self.root.iterdir():
            match = re.fullmatch(r"pickpilot-([0-9a-f]{32})\.bin", path.name)
            if (match and UUID(hex=match[1]) not in known) or re.fullmatch(
                r"\.pickpilot-[0-9a-f]{32}\.tmp", path.name
            ):
                self._path(path.name).unlink(missing_ok=True)

    async def _remove(self, ids: list[UUID]) -> None:
        if not ids:
            return
        # 文件删除不可随数据库回滚。先提交失效状态，再删除正文，最后确认物理清理完成。
        # 任何一步中断都可重入，文件已不存在时也能继续确认。
        async with self._writer_lock():
            for file_id in ids:
                await asyncio.to_thread(self._body(file_id).unlink, missing_ok=True)
            async with self._sessions.begin() as session:
                await session.execute(
                    update(FileRecord)
                    .where(
                        FileRecord.id.in_(ids),
                        FileRecord.deleted_at.is_(None),
                    )
                    .values(deleted_at=utcnow())
                )
