"""本地运行日志。归档事件和费用回执由数据库独立保存，不受日志级别或文件轮转影响。"""

import json
import logging
import os
import re
import sys
from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PureWindowsPath
from uuid import UUID, uuid4

from filelock import FileLock

from pickpilot.core.config import ProjectConfig
from pickpilot.core.exceptions import ConfigError

from .privacy import redact, safe_stack, safe_text

# 只接纳诊断维度，阻止调用方用 DEBUG 将提示词、工具正文或未经审核的补充字典写入普通日志。
_FIELDS = frozenset(
    "case_id run_id parent_run_id task_id parent_task_id attempt_id step_id event_id request_id "
    "model_call_id tool_call_id call_id trace_id span_id parent_span_id worker_id diagnostic_id "
    "config_version revision seq status error_code elapsed_ms duration_ms next_action kind "
    "attempt retry_count cache_hit provider model tool input_tokens output_tokens total_tokens "
    "currency amount cost billing_status count".split()
)
_SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_OWN_FILE = re.compile(r"pickpilot-[A-Za-z0-9][A-Za-z0-9_.-]*\.jsonl")
_BOOT_ID = uuid4().hex
_HEADER = b'{"format":"pickpilot.runtime.v1",'


def _directory(root: Path, name: str) -> Path:
    # 在不同系统都拒绝 Windows 盘符、UNC、NTFS 数据流及相对回退。
    path = PureWindowsPath(name)
    if (
        not path.parts
        or path.anchor
        or ":" in name
        or "\0" in name
        or any(p.casefold() in ("..", ".git") or p.endswith((" ", ".")) for p in path.parts)
    ):
        raise ConfigError("storage.log_dir 必须是项目内专用相对目录")
    return root.resolve().joinpath(*path.parts)


def _check_file(path: Path) -> None:
    # 每次写入前重查，避免启动后日志或锁文件被换成链接而触碰其他文件。
    if path.is_symlink() or path.is_junction():
        raise OSError
    try:
        info = path.stat()
    except FileNotFoundError:
        return
    if not path.is_file() or info.st_nlink != 1:
        raise OSError


def _notice(message: str) -> None:
    try:
        print(message, file=sys.stderr)
    except (OSError, ValueError):
        # 无控制台的后台进程仍可通过 degraded 发现写入故障。
        pass


def _serialize(data: dict[str, object]) -> bytes:
    # 固定首字段用于识别本模块的文件，同名用户文件不参与追加或清理。
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return _HEADER + body[1:].encode() + b"\n"


class _Sink(logging.Handler):
    """Handler 自带线程锁。另用目录级文件锁串行化各个进程和服务的轮转及总容量检查。"""

    def __init__(self, config: ProjectConfig, directory: Path, service: str) -> None:
        options = config.logging
        if not options.rotation_mb or not options.max_total_mb or not options.retention_days:
            raise ConfigError("请设置 logging 的轮转大小、总容量和保留天数")
        self.directory = directory
        self.target = directory / f"pickpilot-{service}.jsonl"
        self.lock_path = directory / ".pickpilot-logs.lock"
        self.timeout = options.lock_timeout_seconds
        self.max_size = int(options.rotation_mb * 1_000_000)
        self.max_total = int(options.max_total_mb * 1_000_000)
        self.keep = options.retention_days * 86400
        self.console = options.console
        self.buffer: deque[bytes] = deque(maxlen=options.buffer_size)
        self.degraded = False
        self.dropped = 0
        super().__init__()

    def _append(self, line: bytes) -> None:
        """仅在持有目录锁时调用。每次写完关文件，便于 Windows 同目录中的其他进程轮转。"""
        now = datetime.now(UTC)
        entries: list[tuple[float, Path, int]] = []
        for path in self.directory.iterdir():
            if not _OWN_FILE.fullmatch(path.name):
                continue
            _check_file(path)
            stat = path.stat()
            with path.open("rb") as source:
                if source.read(len(_HEADER)) != _HEADER:
                    if path == self.target:
                        raise OSError
                    continue
            if now.timestamp() - stat.st_mtime >= self.keep:
                path.unlink()
                continue
            # 每个活动文件最多包含一个 UTC 自然日，避免一直写入同一文件导致旧记录永不过期。
            if path == self.target and (
                stat.st_size + len(line) > self.max_size
                or datetime.fromtimestamp(stat.st_mtime, UTC).date() < now.date()
            ):
                path = path.rename(path.with_suffix(f".{uuid4().hex}.jsonl"))
            entries.append((stat.st_mtime, path, stat.st_size))
        total = sum(size for _, _, size in entries) + len(line)
        for _, path, size in sorted(entries):
            if total <= self.max_total:
                break
            path.unlink()
            total -= size
        _check_file(self.target)
        # 新文件在 POSIX 上只授予当前用户读写权限。Windows 沿用项目工作目录的 ACL。
        fd = os.open(
            self.target, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600
        )
        with os.fdopen(fd, "ab") as output:
            output.write(line)

    def flush(self) -> None:
        assert self.lock is not None  # logging.Handler 初始化时会创建可重入的线程锁。
        with self.lock:
            if not self.buffer:
                return
            try:
                if self.directory.resolve() != self.directory:
                    raise OSError
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                _check_file(self.lock_path)
                with FileLock(self.lock_path, timeout=self.timeout):
                    while self.buffer:
                        self._append(self.buffer[0])
                        self.buffer.popleft()
                self.degraded = False
            except (OSError, RuntimeError):
                # 连锁故障时不能对同一异常递归记日志。仅首次报警，后续写入或关闭时重试。
                if not self.degraded:
                    _notice(
                        "PickPilot 运行日志写入失败，正在限量缓冲，请检查目录权限、空间和文件锁。"
                    )
                self.degraded = True

    def emit(self, record: logging.LogRecord) -> None:
        # 到达 Handler 的数据已脱敏。文件、内存缓冲和控制台都不接收原始异常。
        data = record.msg
        if not isinstance(data, dict):
            return
        if self.console:
            _notice(
                f"{data['timestamp']} {record.levelname} {data['module']} {data['operation']} {data['status']}"
            )
        line = _serialize(data)
        if len(line) > self.max_size:
            # 单条异常过大时保留事件坐标，禁止直接切割 UTF-8 或不完整的 JSON。
            compact = {
                k: data[k]
                for k in (
                    "timestamp",
                    "service",
                    "level",
                    "run_id",
                    "task_id",
                    "event_id",
                    "error_code",
                )
                if k in data
            }
            line = _serialize({**compact, "truncated": True})
        if len(line) > self.max_size:
            self.dropped += 1
            self.degraded = True
            _notice("PickPilot 日志单条记录超过轮转容量，已丢弃，请检查 logging.rotation_mb。")
            return
        # 目录恢复时先写出旧记录，避免新记录挤掉本可保留的第一条。持续故障时每次最多等待一次锁。
        if len(self.buffer) == self.buffer.maxlen:
            self.flush()
            if self.degraded:
                if len(self.buffer) == self.buffer.maxlen:
                    self.dropped += 1
                self.buffer.append(line)
                return
        self.buffer.append(line)
        self.flush()


class RuntimeLog:
    """一个服务实例使用自己的 Logger，不改变全局日志或其他服务的级别和输出目标。"""

    def __init__(self, config: ProjectConfig, *, project_root: Path, service: str) -> None:
        folder = config.storage.log_dir
        level = config.logging.level
        if not folder or not level:
            raise ConfigError("请配置 storage.log_dir 和 logging.level")
        if not _SERVICE.fullmatch(service) or safe_text(service) != service:
            raise ConfigError("运行日志的服务名必须是安全标识")
        try:
            self.version = version("pickpilot")
        except PackageNotFoundError:
            self.version = "unknown"
        self.instance_id = uuid4().hex
        self._options = config.logging
        self._default = level
        self._logger = logging.Logger(service, 1)
        self._logger.propagate = False
        self._sink = _Sink(config, _directory(project_root, folder), service)
        self._logger.addHandler(self._sink)

    @property
    def degraded(self) -> bool:
        return self._sink.degraded

    @property
    def dropped(self) -> int:
        return self._sink.dropped

    def emit(
        self, level: str, operation: str, *, error: BaseException | None = None, **fields: object
    ) -> None:
        """传 module='tasks.worker' 时优先匹配该模块，其次匹配 tasks，最后使用全局级别。"""
        module = fields.get("module")
        module = module if isinstance(module, str) and module else self._logger.name
        key = module
        overrides = self._options.module_levels
        while key and key not in overrides:
            key = key.rpartition(".")[0]
        levels = logging.getLevelNamesMapping()
        priority = levels.get(level, logging.INFO)
        if priority < levels[overrides.get(key, self._default)]:
            return
        data: dict[str, object] = {
            name: value
            for name, value in fields.items()
            if name in _FIELDS
            and (value is None or isinstance(value, (str, int, float, Decimal, UUID)))
        }
        if error is not None:
            data["stack"] = safe_stack(error)
            data["error_type"] = type(error).__name__
            data.setdefault("error_code", type(error).__name__)
        data.setdefault("status", "failed" if error is not None else "ok")
        data.update(
            timestamp=datetime.now(UTC).isoformat(),
            level=logging.getLevelName(priority),
            module=module,
            service=self._logger.name,
            operation=operation,
            instance_id=self.instance_id,
            boot_id=_BOOT_ID,
            pid=os.getpid(),
            version=self.version,
        )
        self._logger.log(priority, redact(data))

    def close(self) -> None:
        self._logger.disabled = True
        self._logger.removeHandler(self._sink)
        assert self._sink.lock is not None
        with self._sink.lock:
            self._sink.flush()
            self._sink.dropped += len(self._sink.buffer)
            self._sink.buffer.clear()
            self._sink.close()
