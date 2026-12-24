"""M02 的统一装配入口。后续 Agent 只需提供已确认的调研输入和任务处理器。"""

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import fields
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.cache import PersistentCache
from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.config.loader import PROJECT_ROOT
from pickpilot.core.database.engine import open_database
from pickpilot.core.database.transaction import UnitOfWork, transaction
from pickpilot.core.exceptions import CacheError, ConfigError, StorageError
from pickpilot.core.storage import FileStore
from pickpilot.core.tasks import Handler, TaskQueue, TaskSettings, Worker


class ResearchServices:
    """连接池和策略由进程共享。每次 transaction 都会创建独立会话，避免协程互相提交数据。"""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        snapshot: ConfigSnapshot,
        *,
        project_root: Path = PROJECT_ROOT,
    ) -> None:
        self.sessions = sessions
        self.snapshot = snapshot
        config = snapshot.config
        # 队列字段与 runtime 同名。只取 TaskSettings 声明的参数，避免把服务端口等误传给队列。
        keys = {f.name for f in fields(TaskSettings)}
        snapshot.require(
            *(f"runtime.{key}" for key in sorted(keys)),
            "runtime.cache_ttl_seconds",
            "research.price_ttl_seconds",
            "storage.media_dir",
            "storage.media_retention_days",
            "storage.cleanup_interval_seconds",
        )
        settings = TaskSettings(**config.runtime.model_dump(include=keys))
        self.tasks = TaskQueue(sessions, settings)
        assert config.storage.cleanup_interval_seconds is not None
        self._cleanup_interval = config.storage.cleanup_interval_seconds
        ordinary, price = config.runtime.cache_ttl_seconds, config.research.price_ttl_seconds
        folder, days = config.storage.media_dir, config.storage.media_retention_days
        # require 已列出所有缺项，此处把可空类型收窄，0 秒仍是合法的禁用配置。
        assert (
            ordinary is not None and price is not None and folder is not None and days is not None
        )
        self.cache = PersistentCache(
            sessions,
            ttl_seconds=ordinary,
            price_ttl_seconds=price,
            wait_seconds=settings.lease_seconds,
            poll_seconds=settings.poll_seconds,
        )
        root = project_root.resolve()
        relative = Path(folder)
        if relative.anchor or ".." in relative.parts or ":" in folder or "\x00" in folder:
            raise ConfigError("storage.media_dir 需要填写项目内的相对目录")
        media = root / relative
        if media == root or media.resolve() != media or not media.is_relative_to(root):
            raise ConfigError("storage.media_dir 需使用项目内独立的媒体目录")
        self.files = FileStore(sessions, root=media, retention_days=days)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[UnitOfWork]:
        """同一事务中用 tasks.enqueue_in(work.session, spec)，避免业务回滚却留下孤立任务。"""
        async with transaction(self.sessions) as work:
            yield work

    def worker(self, worker_id: str, handlers: Mapping[str, Handler]) -> Worker:
        """只领取本执行器已注册处理器的任务，防止媒体任务被普通执行器误领。"""
        return Worker(self.tasks, worker_id, handlers)

    async def run_worker(
        self, worker_id: str, handlers: Mapping[str, Handler], stop: asyncio.Event
    ) -> None:
        """常驻模式启动时先扫描过期资料，之后定期清理。停止时等在途任务安全结束。"""
        worker = self.worker(worker_id, handlers)
        async with asyncio.TaskGroup() as group:
            group.create_task(self._maintenance(stop))
            group.create_task(worker.run(stop))

    async def _maintenance(self, stop: asyncio.Event) -> None:
        # 到期即拒绝访问，删除正文可以稍后重试。清理错误不应打断正在等待回执的付费任务。
        logger = logging.getLogger(__name__)
        while not stop.is_set():
            try:
                await self.files.cleanup_expired()
            except StorageError:
                logger.warning("过期文件清理失败，下一轮将重试，请检查媒体目录和数据库")
            try:
                await self.cache.cleanup_expired()
            except CacheError:
                logger.warning("过期缓存清理失败，下一轮将重试，请检查数据库")
            # 与固定 sleep 不同，退出信号能立即唤醒后台清理，不必等满整个间隔。
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._cleanup_interval)
            except TimeoutError:
                continue


@asynccontextmanager
async def open_services(snapshot: ConfigSnapshot) -> AsyncIterator[ResearchServices]:
    """在应用启动时装配一次。只读配置、导出 SQL 等操作无需创建这些服务。"""
    async with open_database(snapshot.config) as db:
        yield ResearchServices(db.sessions, snapshot)
