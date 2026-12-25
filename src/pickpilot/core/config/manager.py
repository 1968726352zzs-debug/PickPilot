"""项目唯一的配置入口。由应用在启动时创建一个实例，向各模块传入同一版本的快照。"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filelock import FileLock

from pickpilot.core.config.history import ConfigHistory, HistoryEntry
from pickpilot.core.config.loader import PROJECT_ROOT, ConfigDocument, read_document
from pickpilot.core.config.schema import ProjectConfig
from pickpilot.core.config.writer import fields, prepare_update
from pickpilot.core.exceptions import ConfigConflictError, ConfigError


@dataclass(frozen=True)
class ConfigSnapshot:
    """调研开始时保留此对象。后续重新加载只会改变新任务拿到的版本。"""

    version: int
    _config: ProjectConfig = field(repr=False)

    @property
    def config(self) -> ProjectConfig:
        # frozen 只能阻止重新赋值，嵌套的列表和字典仍可被修改。给调用者独立副本，
        # 避免一个子任务重排平台顺序后，影响同一轮的其他子任务。
        return self._config.model_copy(deep=True)

    def require(self, *paths: str) -> None:
        """启用功能前一次列出所有缺失的参数。例如模型模块可要求模型名和超时都已填写。"""
        known = fields(self._config)
        if any(path not in known for path in paths):
            raise ConfigError("模块声明了未知的配置字段，请检查参数路径")
        # 0 次重试、0 元预算、关闭记忆都是明确决策。只有 null 代表尚未定值。
        missing = [path for path in paths if known[path] is None]
        if missing:
            raise ConfigError("启用功能前请填写 " + "、".join(missing))

    def redacted(self) -> dict[str, Any]:
        """供后续调研档案使用。对外展示时连本机凭据名称和目录也不需要暴露。"""
        data = self._config.model_dump(mode="json", exclude={"credential_refs"})
        data["runtime"].pop("host")
        # 百炼域名含业务空间编号。运行档案只需要模型名及参数，无需暴露账号所属空间。
        data["model"].pop("base_url")
        for key in list(data["storage"]):
            if key.endswith("_dir"):
                del data["storage"][key]
        return {"version": self.version, "config": data}


class ConfigManager:
    """校验、加载、保存和回滚分开，便于命令行与后续设置页共用。"""

    def __init__(self, project_root: Path | None = None) -> None:
        # 测试传入临时项目根目录。生产入口固定使用当前项目，配置路径不受环境变量影响。
        self._root = (project_root or PROJECT_ROOT).resolve()
        self.path = self._root / "config" / "config.yaml"
        self._history = ConfigHistory(self._root)
        self._lock = FileLock(self._root / ".pickpilot" / "config.lock")
        self._active: ConfigSnapshot | None = None

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        # 锁文件独立于 config.yaml，替换配置文件时不会顺带替换正在持有的锁。
        # 先取锁再读版本号，否则两个窗口都可能认为自己有权写入下一个版本。
        try:
            (self._root / ".pickpilot").mkdir(exist_ok=True)
            with self._lock:
                yield
        except OSError:
            # 这里不输出系统异常原文，路径、权限和磁盘空间是最先要排查的内容。
            raise ConfigError("无法读写配置或版本记录，请检查项目目录权限和磁盘空间") from None

    def _read(self) -> ConfigDocument:
        document = read_document(self.path)
        self._history.directory(document.config.storage.history_dir)
        return document

    def check(self) -> ProjectConfig:
        """只检查，不创建版本、锁文件或凭据连接，也不改变当前进程使用的版本。"""
        return self._read().config

    @property
    def current(self) -> ConfigSnapshot:
        if self._active is None:
            raise ConfigError("尚无有效配置，请先调用 reload() 加载项目配置")
        return self._active

    def _record_change(self, action: str) -> None:
        """版本记录是配置的事实来源。额外的排障日志只写操作和版本，失败不能让已提交的变更看似失败。"""
        from pickpilot.core.observability.runtime import RuntimeLog

        try:
            log = RuntimeLog(self.current.config, project_root=self._root, service="config")
            try:
                log.emit("INFO", "config." + action, config_version=self.current.version)
            finally:
                log.close()
        except (OSError, ConfigError):
            logging.getLogger(__name__).warning("配置已生效，无法写运行日志，请检查日志目录及设置")

    def reload(self) -> ConfigSnapshot:
        """手动编辑后显式生效。同一文件重读或重启时沿用已有版本。"""
        with self._transaction():
            document = self._read()
            last = self._history.latest()
            if last is None or last.file_digest != document.digest:
                last = self._history.publish(
                    document, version=last.version + 1 if last else 1, action="load", path=self.path
                )
            # 直到解析、校验、版本记录全部成功，才发布新对象。任一步出错都保留旧快照。
            self._active = ConfigSnapshot(last.version, document.config)
            self._record_change("load")
            return self._active

    def history(self) -> list[HistoryEntry]:
        """即使用户手动改坏了 YAML，仍可以查看有哪些历史版本。"""
        if not self._history.index.exists():
            return []
        with self._transaction():
            return [self._history.read(n) for n in self._history.numbers()]

    def _base(self, expected_version: int) -> ConfigDocument:
        last = self._history.latest()
        if last is None or type(expected_version) is not int or expected_version != last.version:
            raise ConfigConflictError("配置版本已变化或尚未加载，请重新加载后再操作")
        document = self._read()
        # 只比版本号无法发现外部编辑器刚保存、还没被 PickPilot 重新加载的修改。
        if document.digest != last.file_digest:
            raise ConfigConflictError("配置文件在其他窗口有新修改，请先重新加载")
        return document

    def preview(self, changes: Mapping[str, Any], *, expected_version: int) -> tuple[str, ...]:
        """返回实际变化的字段路径，便于设置页提示用户。凭据别名等原始值不进入预览。"""
        with self._transaction():
            base = self._base(expected_version)
            candidate = prepare_update(base, changes)
            self._history.directory(candidate.config.storage.history_dir)
            old = fields(base.config)
            return tuple(
                path for path, value in fields(candidate.config).items() if value != old[path]
            )

    def save(self, changes: Mapping[str, Any], *, expected_version: int) -> ConfigSnapshot:
        """按完整路径提交一批修改。必须携带打开设置页时看到的版本号。"""
        with self._transaction():
            base = self._base(expected_version)
            return self._commit(base, changes, expected_version)

    def rollback(self, version: int, *, expected_version: int) -> ConfigSnapshot:
        """把历史参数作为一次新修改。旧记录完整保留，版本号始终向前增长。"""
        with self._transaction():
            base = self._base(expected_version)
            # 回滚也可能由新进程发起。兼容旧快照时，沿用锁内已校验的当前文件配置。
            target = self._history.restore(version, current=base.config)
            return self._commit(base, fields(target), expected_version, restored_from=version)

    def _commit(
        self,
        base: ConfigDocument,
        changes: Mapping[str, Any],
        expected_version: int,
        *,
        restored_from: int | None = None,
    ) -> ConfigSnapshot:
        candidate = prepare_update(base, changes)
        version = expected_version
        if candidate.digest != base.digest:
            version += 1
            entry = self._history.publish(
                candidate,
                version=version,
                action="rollback" if restored_from is not None else "save",
                path=self.path,
                previous=base.raw,
                restored_from=restored_from,
            )
            version = entry.version
        self._active = ConfigSnapshot(version, candidate.config)
        if version != expected_version:
            self._record_change("rollback" if restored_from is not None else "save")
        return self._active
