"""维护本地版本号、修改时间和可回滚的参数快照。历史文件不会作为启动配置。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, PositiveInt, ValidationError

from pickpilot.core.config.loader import ConfigDocument, validate_config
from pickpilot.core.config.schema import ProjectConfig
from pickpilot.core.config.writer import atomic_write
from pickpilot.core.exceptions import ConfigError

Action = Literal["load", "save", "rollback"]


class HistoryEntry(BaseModel):
    """版本目录只存定位信息。将来修改存储路径，旧记录仍能找到原来的快照。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)

    version: PositiveInt
    created_at: str
    action: Action
    restored_from: PositiveInt | None
    file_digest: str
    snapshot_dir: str
    snapshot_digest: str


class ConfigHistory:
    def __init__(self, root: Path) -> None:
        self.root = root
        # 索引位置固定，避免必须先成功解析配置文件，才能查看已有版本号。
        self.index = root / ".pickpilot" / "versions"

    def directory(self, value: str | None) -> Path:
        """只写到项目内，防止移动项目后把快照写到旧项目或外部共享目录。"""
        if not value:
            raise ConfigError("storage.history_dir　记录版本前需填写项目内相对目录")
        relative = Path(value)
        if relative.anchor or ".." in relative.parts or ":" in value or "\0" in value:
            raise ConfigError("storage.history_dir　请填写项目内相对目录")
        path = (self.root / relative).resolve()
        if (
            path == self.root
            or not path.is_relative_to(self.root)
            or ".git" in {p.lower() for p in path.parts}
        ):
            raise ConfigError("storage.history_dir　目录必须位于项目内且不能指向 Git 目录")
        if path.exists() and not path.is_dir():
            raise ConfigError("storage.history_dir　目标必须是目录")
        return path

    def _entry_path(self, version: int) -> Path:
        return self.index / f"{version:08d}.json"

    def _snapshot_path(self, entry: HistoryEntry) -> Path:
        return self.directory(entry.snapshot_dir) / f"pickpilot-config-v{entry.version:08d}.json"

    def read(self, version: int) -> HistoryEntry:
        if type(version) is not int or version < 1:
            raise ConfigError("配置版本号必须为正整数")
        try:
            entry = HistoryEntry.model_validate_json(self._entry_path(version).read_bytes())
        except FileNotFoundError:
            raise ConfigError(f"找不到配置版本 {version}") from None
        except ValidationError:
            raise ConfigError(f"配置版本 {version} 的记录已损坏") from None
        if entry.version != version:
            raise ConfigError(f"配置版本 {version} 的记录不匹配")
        return entry

    def numbers(self) -> list[int]:
        return sorted(int(p.stem) for p in self.index.glob("*.json") if p.stem.isdecimal())

    def latest(self) -> HistoryEntry | None:
        versions = self.numbers()
        return self.read(versions[-1]) if versions else None

    def restore(self, version: int, *, current: ProjectConfig) -> ProjectConfig:
        """回滚前先检查历史文件是否损坏，再按今天的规则校验当时的参数。"""
        entry = self.read(version)
        try:
            raw = self._snapshot_path(entry).read_bytes()
        except FileNotFoundError:
            raise ConfigError(f"配置版本 {version} 缺少快照，请检查原保存目录") from None
        if sha256(raw).hexdigest() != entry.snapshot_digest:
            raise ConfigError(f"配置版本 {version} 的快照内容已变化，无法回滚")
        # 强类型规则和普通配置加载保持一致。快照只保存值，当前 YAML 的说明仍由写入器保留。
        try:
            values = json.loads(raw)
        except (ValueError, RecursionError):
            raise ConfigError(f"配置版本 {version} 的快照格式不正确") from None

        # 旧快照只在内存中兼容，不改历史文件和摘要。缺失的本地策略沿用当前值，
        # 未记录的价格一律按空价表处理，避免把当前单价与历史币种或价目版本混用。
        model = values.get("model") if isinstance(values, dict) else None
        if isinstance(model, dict) and "context" not in model:
            # 曾经启用的显式缓存也不能随本地策略带回旧版。缺少整组时按隐式模式恢复。
            model["context"] = current.model.context.model_dump(exclude={"prices", "prompt_cache"})
            agent = values.get("agent")
            versions = agent.get("prompt_versions") if isinstance(agent, dict) else None
            # 旧版空映射代表仅使用直接文本调用。已有任务模板才需要补充汇总提示词，
            # 且任何已记录的版本（包括非法值）都不得被当前值悄悄替换。
            if (
                isinstance(versions, dict)
                and "context" not in versions
                and versions.keys() - {"common"}
            ):
                version_now = current.agent.prompt_versions.get("context")
                if version_now is None:
                    raise ConfigError("回滚旧版任务模板前请配置 agent.prompt_versions.context")
                versions["context"] = version_now
        elif isinstance(model, dict) and isinstance(model.get("context"), dict):
            # 仅补旧版从未定义的本地策略。原有必填项缺失、显式空值和非法值照常校验。
            for key in ("target_ratio", "pressure_ratio", "recent_tokens"):
                model["context"].setdefault(key, getattr(current.model.context, key))
        return validate_config(values)

    def publish(
        self,
        document: ConfigDocument,
        *,
        version: int,
        action: Action,
        path: Path,
        previous: bytes | None = None,
        restored_from: int | None = None,
    ) -> HistoryEntry:
        """调用者持有项目文件锁。先准备历史，最后一步才替换生效文件。"""
        directory = self.directory(document.config.storage.history_dir)
        # 只保存模型允许的参数和凭据别名。用户写在注释里的私有备注不会进入历史文件。
        raw = document.config.model_dump_json(indent=2).encode("utf-8")
        # 若进程在写完快照、登记版本前退出，目录里会有一份没有索引的快照。
        # 让出已占用的编号，不覆盖遗留文件，也避免后续每次保存都被它阻塞。
        while (directory / f"pickpilot-config-v{version:08d}.json").exists():
            version += 1
        entry = HistoryEntry(
            version=version,
            created_at=datetime.now(UTC).isoformat(),
            action=action,
            restored_from=restored_from,
            file_digest=document.digest,
            snapshot_dir=directory.relative_to(self.root).as_posix(),
            snapshot_digest=sha256(raw).hexdigest(),
        )
        snapshot = self._snapshot_path(entry)
        index = self._entry_path(version)
        if snapshot.exists() or index.exists():
            raise ConfigError(f"配置版本 {version} 已存在，无法覆盖历史记录")

        atomic_write(snapshot, raw)
        try:
            atomic_write(index, entry.model_dump_json(indent=2).encode("utf-8"))
            if previous is not None:
                atomic_write(path, document.raw, expected=previous)
        except (OSError, ConfigError):
            # 只清理本轮新建的两个文件。保存失败不会产生一条看似已生效的版本。
            index.unlink(missing_ok=True)
            snapshot.unlink(missing_ok=True)
            raise
        return entry
