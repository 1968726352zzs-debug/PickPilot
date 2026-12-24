"""通过数据库中的短事务合并同一查询。外部请求期间不占用数据库连接。"""

import asyncio
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import CacheError, StorageError

from .contracts import CacheKey, CacheResult, CacheValue, summary
from .models import CacheEntry
from .scope import is_revoked, lock_case


@asynccontextmanager
async def _safe_access() -> AsyncIterator[None]:
    try:
        yield
    except StorageError:
        raise CacheError("选购或关联文件不可用，请核对授权和有效期") from None
    except (SQLAlchemyError, OSError):
        # 提交响应丢失时不知道供应商是否已扣费，禁止在异常处理器里重放 loader。
        raise CacheError("缓存读写失败，请核对数据库和调用回执后再处理") from None


class PersistentCache:
    """查询前先查表，未命中才竞争占位。等待方不因超时自动接管可能计费的请求。"""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        ttl_seconds: float,
        price_ttl_seconds: float,
        wait_seconds: float,
        poll_seconds: float,
    ) -> None:
        for seconds in (ttl_seconds, price_ttl_seconds, wait_seconds, poll_seconds):
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
                raise CacheError("请先设置有效的缓存时长和等待参数")
        if wait_seconds == 0 or poll_seconds == 0:
            raise CacheError("等待时长和轮询间隔须为正数")
        self._sessions = sessions
        self._ttl = ttl_seconds
        self._price_ttl = price_ttl_seconds
        self._wait = wait_seconds
        self._poll = poll_seconds

    def _seconds(self, key: CacheKey) -> float:
        return self._price_ttl if key.is_price else self._ttl

    def _deadline(self, key: CacheKey, observed: datetime, limit: datetime) -> datetime:
        # 时效从实际核价或观察时间起算，不能靠晚入库延长。读取时还会应用当前更短的设置。
        try:
            return min(limit, observed + timedelta(seconds=self._seconds(key)))
        except OverflowError:
            raise CacheError("缓存时效超出可用时间范围") from None

    @staticmethod
    async def _find(session: AsyncSession, key: CacheKey) -> CacheEntry | None:
        return await session.scalar(
            select(CacheEntry).where(
                CacheEntry.case_id == key.case_id,
                CacheEntry.scope_hash == key.scope_hash,
                CacheEntry.key_hash == key.key_hash,
            )
        )

    def _hit(self, key: CacheKey, row: CacheEntry | None) -> CacheResult | None:
        if row is None or row.state != "ready":
            return None
        if row.payload is None or row.observed_at is None or row.expires_at is None:
            raise CacheError("缓存记录不完整，请核对后失效处理")
        deadline = self._deadline(key, row.observed_at, row.expires_at)
        if not row.observed_at <= utcnow() < deadline:
            return None
        return CacheResult(row.payload, row.observed_at, deadline, hit=True)

    async def get(self, key: CacheKey) -> CacheResult | None:
        """只读，不触发供应商查询。撤权和删除文件时，派生缓存会在同一事务中清空。"""
        async with _safe_access(), self._sessions() as session:
            return self._hit(key, await self._find(session, key))

    @staticmethod
    async def _authorize(session: AsyncSession, key: CacheKey) -> datetime | None:
        # 仅在占位和回写时加锁。若撤权先提交，旧的 worker 无权再占位或发布。
        await lock_case(session, key.case_id)
        if await is_revoked(session, key.case_id, key.scope_hash):
            raise CacheError("本次授权已撤回")
        if key.file_id is None:
            return None
        # 只有派生查询需要读取文件元数据。延迟导入让缓存模型和附件服务可独立注册。
        from pickpilot.core.storage.access import active_record

        file = await active_record(session, key.case_id, key.file_id, key.scope_hash)
        return file.expires_at

    async def get_or_load(
        self, key: CacheKey, loader: Callable[[], Awaitable[CacheValue]], *, refresh: bool = False
    ) -> CacheResult:
        """购买前等需强制核价的场景传 refresh=True，刷新失败时旧结果也不再可用。"""
        if self._seconds(key) == 0:
            raise CacheError("该类缓存已禁用，请通过任务队列独立调度")
        async with _safe_access():
            # 命中不加写锁。记住所见版本，避免两个同时发起的主动刷新串行执行两遍。
            async with self._sessions() as session:
                initial = await self._find(session, key)
                hit = self._hit(key, initial)
                if hit is not None and not refresh:
                    return hit
                seen = initial.id if initial else None
            if initial is not None and initial.state == "pending":
                # 即使等待期间发生刷新、撤权或清理，也不能私自重新发起另一笔查询。
                return await self._wait_for_result(key, initial.id)
            async with self._sessions.begin() as session:
                await self._authorize(session, key)
                row = await self._find(session, key)
                if row is not None and row.state == "uncertain":
                    raise CacheError("此前调用状态不明，请先核对回执")
                if row is not None and row.state == "pending":
                    owner = False
                    token = row.id
                else:
                    hit = self._hit(key, row)
                    if hit is not None and row is not None and (not refresh or row.id != seen):
                        return hit
                    if row is not None:
                        await session.execute(delete(CacheEntry).where(CacheEntry.id == row.id))
                    owner = True
                    token = uuid4()
                    session.add(
                        CacheEntry(
                            id=token,
                            case_id=key.case_id,
                            scope_hash=key.scope_hash,
                            key_hash=key.key_hash,
                            file_id=key.file_id,
                            state="pending",
                        )
                    )
            if not owner:
                return await self._wait_for_result(key, token)
            return await self._load(key, token, loader)

    async def _wait_for_result(self, key: CacheKey, token: UUID) -> CacheResult:
        end = monotonic() + self._wait
        while True:
            async with self._sessions() as session:
                row = await self._find(session, key)
                if row is None or row.id != token or row.state == "uncertain":
                    raise CacheError("合并的调用已失效或状态不明，请先核对回执")
                hit = self._hit(key, row)
                if hit is not None:
                    return hit
                if row.state != "pending":
                    raise CacheError("合并的查询结果已到期")
            remaining = end - monotonic()
            if remaining <= 0:
                raise CacheError("等待同一查询超时，请核对任务状态，避免重复扣费")
            await asyncio.sleep(min(remaining, self._poll))

    async def _load(
        self, key: CacheKey, token: UUID, loader: Callable[[], Awaitable[CacheValue]]
    ) -> CacheResult:
        try:
            try:
                loaded = await loader()
            except Exception:
                # 供应商异常中可能包含签名链接或密钥，不能把原异常及其上下文放进日志。
                raise CacheError("查询未成功，请先核对调用回执") from None
            if not isinstance(loaded, CacheValue) or any(
                not isinstance(moment, datetime) or moment.utcoffset() is None
                for moment in (loaded.observed_at, loaded.expires_at)
            ):
                raise CacheError("请提供带有效核验时点和许可期限的查询结果")
            payload = summary(loaded.value)
            deadline = self._deadline(key, loaded.observed_at, loaded.expires_at)
            async with self._sessions.begin() as session:
                file_limit = await self._authorize(session, key)
                if file_limit is not None:
                    deadline = min(deadline, file_limit)
                if not loaded.observed_at <= utcnow() < deadline:
                    raise CacheError("查询结果已过期或核验时点不正确")
                # 带本次令牌的条件更新禁止旧执行者写回。删除占位后，即使又有人发起查询，
                # 迟到的旧响应也无法更新新占位或绕过撤权重新插入结果。
                published = await session.scalar(
                    update(CacheEntry)
                    .where(
                        CacheEntry.id == token,
                        CacheEntry.state == "pending",
                    )
                    .values(
                        state="ready",
                        payload=payload,
                        observed_at=loaded.observed_at,
                        expires_at=deadline,
                    )
                    .returning(CacheEntry.id)
                )
                if published is None:
                    raise CacheError("查询占位已失效，结果已丢弃")
            return CacheResult(payload, loaded.observed_at, deadline, hit=False)
        except (Exception, asyncio.CancelledError):
            # 未知费用的调用不自动重试。进程强退或这里断线时仍有 pending 阻止再次派发。
            async with self._sessions.begin() as session:
                await session.execute(
                    update(CacheEntry)
                    .where(
                        CacheEntry.id == token,
                        CacheEntry.state == "pending",
                    )
                    .values(state="uncertain")
                )
            raise

    async def invalidate(self, key: CacheKey, *, reconciled: bool = False) -> bool:
        """对账确认未重复付费且原调用已结束后，才允许销毁未决占位。"""
        async with _safe_access(), self._sessions.begin() as session:
            await lock_case(session, key.case_id)
            row = await self._find(session, key)
            if row is None:
                return False
            if row.state != "ready" and reconciled is not True:
                raise CacheError("此查询仍在执行或状态不明，请先核对回执")
            await session.delete(row)
            return True

    async def cleanup_expired(self) -> int:
        """只清理已到期的成功结果。撤权记录和未核账的占位不能随 TTL 被清空。"""
        async with _safe_access(), self._sessions.begin() as session:
            removed = await session.scalars(
                delete(CacheEntry)
                .where(
                    CacheEntry.expires_at <= utcnow(),
                    CacheEntry.state == "ready",
                )
                .returning(CacheEntry.id)
            )
            return len(removed.all())
