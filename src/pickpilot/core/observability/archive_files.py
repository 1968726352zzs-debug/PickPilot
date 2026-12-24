"""按导出包发布与清理。本模块只处理自己创建的目录和固定文件名。"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from filelock import AsyncFileLock

from pickpilot.core.config import ProjectConfig
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import TraceError

_FILES = frozenset(
    (
        "report.md",
        "events.jsonl",
        "interactions.jsonl",
        "evidence.json",
        "config.redacted.json",
        "manifest.json",
    )
)
_MARK = ".pickpilot-export.json"
_PACKAGE = re.compile(r"(?:pickpilot-([a-f0-9]{32})|\.pickpilot-([a-f0-9]{32})\.tmp)")


@dataclass
class Package:
    case_id: UUID
    expires_at: datetime
    runs: dict[int, UUID] = field(default_factory=dict)
    files: dict[Path, str] = field(default_factory=dict)

    def add(self, revision: int, run_id: UUID, files: dict[str, str]) -> Path:
        if _FILES != files.keys():
            raise TraceError("单轮档案文件不完整")
        self.runs[revision] = run_id
        folder = Path(str(self.case_id), str(revision), str(run_id))
        self.files.update({folder / name: content for name, content in files.items()})
        return folder


def _plain(path: Path) -> bool:
    # Windows 的目录联接与符号链接一样可以把读写重定向到项目之外。
    return not path.is_symlink() and not path.is_junction()


def _unlink_owned(folder: Path, files: list[Path]) -> None:
    # 禁止递归删除目录，用户放在包里的笔记和其他无关文件保持原样。
    for relative in [*files, Path(_MARK)]:
        path = folder / relative
        if any(not _plain(p) for p in (path, *path.parents) if p.is_relative_to(folder)):
            raise TraceError("导出包内存在链接，无法安全清理")
        if path.is_file():
            path.unlink()
    directories = {p for f in files for p in f.parents}
    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        target = folder / directory
        if target.is_dir() and not any(target.iterdir()):
            target.rmdir()


class ExportStore:
    def __init__(self, root: Path, config: ProjectConfig) -> None:
        days = config.logging.export_retention_days
        limit = config.logging.export_max_mb
        relative = config.storage.export_dir
        if not days or not limit or not relative:
            raise TraceError("请设置导出目录、保留天数和导出总容量")
        self.retention = timedelta(days=days)
        self.limit = int(limit * 1_000_000)
        path = Path(relative)
        if (
            path.anchor
            or not path.parts
            or ".." in path.parts
            or ":" in relative
            or "\x00" in relative
            or any(s.lower() == ".git" for s in path.parts)
        ):
            raise TraceError("导出目录应为项目内的独立相对目录")
        self.base = root.resolve()
        self.root = self.base / path

    def lock(self) -> AsyncFileLock:
        # 导出、过期清理和撤权串行化。持锁之后重新读取事件，防止用撤销前的快照发布新包。
        if self.root.resolve() != self.root or not self.root.is_relative_to(self.base):
            raise TraceError("导出目录不能重定向")
        lock = self.root / ".pickpilot-export.lock"
        if not _plain(lock):
            raise TraceError("档案锁路径异常")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return AsyncFileLock(lock)

    def cleanup(self, purge: UUID | None = None) -> tuple[int, int]:
        """返回已删除的包数和保留字节数。只信任经 UUID、版本和固定名称重建的相对路径。"""
        count, used = 0, 0
        now = utcnow()
        for folder in self.root.iterdir():
            match = _PACKAGE.fullmatch(folder.name)
            if not match or not _plain(folder) or not folder.is_dir():
                continue
            marker = folder / _MARK
            if not _plain(marker) or not marker.is_file():
                continue
            try:
                info = json.loads(marker.read_text(encoding="utf-8"))
                if info["package"] != (match[1] or match[2]):
                    continue
                case = Path(str(UUID(info["case_id"])))
                runs = {int(k): UUID(v) for k, v in info["runs"].items()}
                expiry = min(
                    datetime.fromisoformat(info["expires_at"]),
                    datetime.fromisoformat(info["created_at"]) + self.retention,
                )
                if not runs or expiry.utcoffset() is None:
                    continue
            except (ValueError, KeyError, AttributeError, TypeError, OverflowError):
                # 未识别的文件不属于自动清理范围。
                continue
            files = [
                case / str(rev) / str(rid) / name for rev, rid in runs.items() for name in _FILES
            ]
            if info.get("index") is True:
                files.append(case / "index.md")
            if match[2] or expiry <= now or purge in runs.values():
                _unlink_owned(folder, files)
                count += 1
            else:
                used += marker.stat().st_size
                for file in files:
                    path = folder / file
                    if not path.resolve().is_relative_to(folder):
                        raise TraceError("已导出档案路径异常")
                    if path.is_file():
                        used += path.stat().st_size
        return count, used

    def publish(self, data: Package) -> Path:
        # 新包写完后在同一文件系统重命名发布。超限时保留现有有效包。
        key = uuid4().hex
        staging = self.root / f".pickpilot-{key}.tmp"
        target = self.root / f"pickpilot-{key}"
        info = json.dumps(
            {
                "package": key,
                "created_at": utcnow().isoformat(),
                "expires_at": data.expires_at.isoformat(),
                "case_id": str(data.case_id),
                "runs": {k: str(v) for k, v in data.runs.items()},
                "index": Path(str(data.case_id), "index.md") in data.files,
            }
        )
        _, used = self.cleanup()
        size = len(info.encode()) + sum(len(value.encode()) for value in data.files.values())
        if used + size > self.limit:
            raise TraceError("档案导出容量不足，请清理旧包或调整 logging.export_max_mb")
        staging.mkdir(mode=0o700)
        try:
            (staging / _MARK).write_text(info, encoding="utf-8")
            for name, content in data.files.items():
                path = staging / name
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8", newline="\n")
            if utcnow() >= data.expires_at:
                raise TraceError("导出期间保留期限已过，请重试")
            staging.rename(target)
        finally:
            if staging.exists():
                _unlink_owned(staging, list(data.files))
        return target
