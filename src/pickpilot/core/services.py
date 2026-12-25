"""调研服务统一装配入口。后续 Agent 只需提供已确认的调研输入和任务处理器。"""

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import fields
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.cache import PersistentCache
from pickpilot.core.config import ConfigManager, ConfigSnapshot, ProjectConfig
from pickpilot.core.config.loader import PROJECT_ROOT
from pickpilot.core.database.engine import open_database
from pickpilot.core.database.transaction import UnitOfWork, transaction
from pickpilot.core.exceptions import CacheError, ConfigError, StorageError, TraceError
from pickpilot.core.llm import ModelService, Tokenizers
from pickpilot.core.observability.archive import Archive
from pickpilot.core.observability.events import cleanup_events
from pickpilot.core.observability.gateway import CallGateway
from pickpilot.core.observability.ledger import CostLedger
from pickpilot.core.observability.runtime import RuntimeLog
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
        manager: ConfigManager | None = None,
        tokenizers: Tokenizers | None = None,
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
            "logging.trace_retention_days",
            "logging.export_retention_days",
            "storage.export_dir",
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
        # 同一轮保留启动配置用于复盘。若应用持有 M01 管理器，后续付费请求还要遵守最新预算。
        self.log = RuntimeLog(config, project_root=root, service="research")
        self._manager = manager
        self.archive = Archive(sessions, self._policy, project_root=root)
        self.ledger = CostLedger(sessions, lambda: self._policy().budget)
        self.calls = CallGateway(sessions, self._policy, self.ledger, self.log)
        self.llm = ModelService(snapshot, self.calls, project_root=root, tokenizers=tokenizers)

    def _policy(self) -> ProjectConfig:
        """运行沿用启动时的目录，权限、预算和保留限制每次从已生效配置读取。"""
        config = self.snapshot.config
        if self._manager:
            latest = self._manager.current.config
            config.logging = latest.logging
            config.budget = latest.budget
        return config

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[UnitOfWork]:
        """同一事务中用 tasks.enqueue_in(work.session, spec)，避免业务回滚却留下孤立任务。"""
        async with transaction(self.sessions) as work:
            yield work

    def worker(self, worker_id: str, handlers: Mapping[str, Handler]) -> Worker:
        """只领取本执行器已注册处理器的任务，防止媒体任务被普通执行器误领。"""
        return Worker(self.tasks, worker_id, handlers, runtime=self.log)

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
            try:
                await cleanup_events(self.sessions, self._policy())
                await self.archive.cleanup_expired()
            except (TraceError, ConfigError, SQLAlchemyError, OSError) as exc:
                await asyncio.to_thread(
                    self.log.emit,
                    "WARNING",
                    "archive.cleanup",
                    error=exc,
                    next_action="retry",
                    config_version=self.snapshot.version,
                )
            # 与固定 sleep 不同，退出信号能立即唤醒后台清理，不必等满整个间隔。
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._cleanup_interval)
            except TimeoutError:
                continue


@asynccontextmanager
async def open_services(
    snapshot: ConfigSnapshot, *, manager: ConfigManager | None = None
) -> AsyncIterator[ResearchServices]:
    """在应用启动时装配一次。只读配置、导出 SQL 等操作无需创建这些服务。"""
    async with open_database(snapshot.config) as db:
        services = ResearchServices(db.sessions, snapshot, manager=manager)
        try:
            yield services
        finally:
            await asyncio.to_thread(services.log.close)
