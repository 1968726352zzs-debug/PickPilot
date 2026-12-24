"""M03 离线检查。使用临时项目目录、模拟错误和虚构字段，整个过程不读系统凭据。"""

import json
import logging
import os
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from filelock import FileLock
from pydantic import SecretStr

from pickpilot.core.config import ProjectConfig
from pickpilot.core.exceptions import ConfigError
from pickpilot.core.observability.privacy import redact, safe_text
from pickpilot.core.observability.runtime import RuntimeLog


@pytest.fixture
def config(config_snapshot) -> ProjectConfig:
    # 改变仅对内存副本生效，确保用户更改日志配置也不会向真实目录写日志。
    conf = config_snapshot.config
    conf.storage.log_dir = "logs"
    conf.logging.level = "INFO"
    conf.logging.retention_days = 2
    conf.logging.rotation_mb = 1
    conf.logging.max_total_mb = 10
    conf.logging.module_levels = {}
    conf.logging.console = False
    conf.logging.buffer_size = 2
    conf.logging.lock_timeout_seconds = 0.05
    return conf


def read_logs(tmp_path: Path) -> list[dict]:
    # 每一行都必须能解析，跨实例写入时尤其不能拼成半条 JSON。
    return [
        json.loads(line)
        for path in (tmp_path / "logs").glob("*.jsonl")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]


def test_redact_recursive_data_preserves_business_values_and_usage():
    run = uuid4()
    fake = "DO_NOT_PUBLISH"
    original = {
        "run_id": run,
        "task_id": run.hex,
        "trace_id": "1" * 32,
        "amount": Decimal("12.30"),
        "attempt": 0,
        "cache_hit": False,
        "inputs": [
            {
                "Authorization": fake,
                "X_api-key": fake,
                "sEt-CookiE": fake,
                "private-key": fake,
                "credential_refs": {"database": fake},
            }
        ],
        "reasoning_content": fake,
        "chain_of_thought": fake,
        "messages": [
            {"type": "thinking", "text": fake},
            {"channel": "analysis", "body": fake},
            {"role": "assistant", "text": "答复"},
        ],
        "验证码": fake,
        "收货地址": fake,
        "orderNumber": fake,
        "person": {"Phone": fake, "收件人": fake},
        "unsupported": SecretStr(fake),
        "debug": b"DO_NOT_PUBLISH",
        "response": {"reasoning_tokens": 4, "input_tokens": 13, "output_tokens": None},
        "config": {"max_tokens": 500, "worker_concurrency": 2},
        "public_reason": "B 清洁后木地板未见毛团",
        "source": "https://example.test/item?X-Amz-Signature=DO_NOT_PUBLISH#DO_NOT_PUBLISH",
    }
    clean = redact(original)
    assert clean["source"] == "https://example.test/item"
    assert original["inputs"][0]["Authorization"] == fake
    assert fake not in json.dumps(clean)
    assert clean["run_id"] == str(run) and clean["task_id"] == run.hex
    assert clean["trace_id"] == "1" * 32 and clean["amount"] == "12.30"
    assert clean["attempt"] == 0 and clean["cache_hit"] is False
    assert clean["messages"][-1] == original["messages"][-1]
    assert clean["response"] == original["response"] and clean["config"] == original["config"]
    assert clean["public_reason"] == original["public_reason"]
    assert redact(clean) == clean


@pytest.mark.parametrize(
    "value",
    [
        "Authorization: Bearer DO_NOT_PUBLISH",
        "token=DO_NOT_PUBLISH",
        '{"password": "DO_NOT_PUBLISH"}',
        "Cookie: key=DO_NOT_PUBLISH; value=DO_NOT_PUBLISH",
        "网页提示：验证码是DO_NOT_PUBLISH",
        "api-key: DO_NOT_PUBLISH",
        "postgresql+asyncpg://app:DO_NOT_PUBLISH@localhost/db",
        "https://usr:DO_NOT_PUBLISH@example.test/",
        "sk-DO_NOT_PUBLISH",
        "ei_DO_NOT_PUBLISH",
        "xm_live_DO_NOT_PUBLISH",
        "data:image/png;base64,DO_NOT_PUBLISH",
        "<think>DO_NOT_PUBLISH</think>",
        "C:/Users/DO_NOT_PUBLISH",
        "/home/DO_NOT_PUBLISH",
    ],
)
def test_private_text_is_not_recorded(value):
    assert "DO_NOT_PUBLISH" not in safe_text(value)


def test_non_json_value_and_cycles_do_not_trigger_private_repr():
    class Private:
        def __repr__(self):
            raise AssertionError("不应读取对象内部信息")

    data = [Private(), float("inf")]
    data.append(data)
    assert redact(data) == ["[REDACTED]", None, "[REDACTED]"]


def test_services_level_trace_and_safe_exception_stack(tmp_path, config, capsys):
    root_handlers = tuple(logging.getLogger().handlers)
    config.logging.module_levels = {"queue": "DEBUG", "queue.verbose": "ERROR"}
    config.logging.console = True
    worker = RuntimeLog(config, project_root=tmp_path, service="worker")
    cli = RuntimeLog(config, project_root=tmp_path, service="cli")
    run = uuid4()
    worker.emit("DEBUG", "ignored")
    worker.emit("INFO", "ignored", module="queue.verbose.child")
    worker.emit(
        "DEBUG",
        "task.started",
        module="queue.worker",
        run_id=run,
        trace_id="f" * 32,
        span_id="e" * 16,
        status="running",
        elapsed_ms=3,
        task_id=run,
        request_body="DO_NOT_PUBLISH",
        password="DO_NOT_PUBLISH",
    )
    try:
        raise ValueError("DO_NOT_PUBLISH")
    except ValueError as error:
        cli.emit(
            "ERROR",
            "query.failed",
            error=error,
            run_id=run,
            error_code="QUERY_FAILED",
            next_action="复核记录",
            extra={"body": "DO_NOT_PUBLISH"},
        )
    cli.close()
    worker.close()
    rows = read_logs(tmp_path)
    assert len(rows) == 2
    assert len(list((tmp_path / "logs").glob("*.jsonl"))) == 2
    started = next(x for x in rows if x["service"] == "worker")
    assert started["level"] == "DEBUG" and started["module"] == "queue.worker"
    assert started["trace_id"] == "f" * 32 and started["span_id"] == "e" * 16
    assert started["task_id"] == str(run) and started["elapsed_ms"] == 3
    failed = next(x for x in rows if x["service"] == "cli")
    assert failed["error_type"] == "ValueError" and failed["error_code"] == "QUERY_FAILED"
    assert failed["status"] == "failed" and failed["next_action"] == "复核记录"
    assert "test_services_level_trace_and_safe_exception_stack" in failed["stack"][-1]
    assert (
        started["instance_id"] != failed["instance_id"] and started["boot_id"] == failed["boot_id"]
    )
    assert failed["version"] and datetime.fromisoformat(failed["timestamp"]).tzinfo is not None
    assert "DO_NOT_PUBLISH" not in json.dumps(rows)
    assert "test_runtime_logs.py" not in str(rows)
    console = capsys.readouterr().err
    assert "query.failed" in console and "DO_NOT_PUBLISH" not in console
    assert tuple(logging.getLogger().handlers) == root_handlers


@pytest.mark.parametrize(
    "folder",
    [
        ".",
        "../other",
        "logs/../file",
        r"C:\Users\private",
        r"\\server\logs",
        ".git/logs",
        "logs:stream",
    ],
)
def test_rejects_unsafe_folder(config, tmp_path, folder):
    config.storage.log_dir = folder
    with pytest.raises(ConfigError, match="storage.log_dir"):
        RuntimeLog(config, project_root=tmp_path, service="worker")


def test_missing_settings_and_invalid_service_are_rejected(config, tmp_path):
    with pytest.raises(ConfigError):
        RuntimeLog(config, project_root=tmp_path, service="../worker")
    config.logging.rotation_mb = None
    with pytest.raises(ConfigError):
        RuntimeLog(config, project_root=tmp_path, service="worker")


def test_unwritable_directory_buffer_is_bounded_retried_and_not_leaked(tmp_path, config, capsys):
    # 用普通文件占住预期目录，跨平台模拟无写入权限。
    blocked = tmp_path / "logs"
    blocked.write_text("user-data", encoding="utf-8")
    log = RuntimeLog(config, project_root=tmp_path, service="cli")
    for i in range(3):
        log.emit("INFO", "task", seq=i, token="DO_NOT_PUBLISH")
    assert log.degraded and log.dropped == 1
    assert blocked.read_text(encoding="utf-8") == "user-data"
    assert capsys.readouterr().err.count("失败") == 1
    blocked.unlink()
    log.close()
    assert not log.degraded
    assert [r["seq"] for r in read_logs(tmp_path)] == [1, 2]
    assert "DO_NOT_PUBLISH" not in str(read_logs(tmp_path))


def test_lock_contention_is_bounded_and_recoverable(config, tmp_path):
    folder = tmp_path / "logs"
    folder.mkdir()
    lock = FileLock(folder / ".pickpilot-logs.lock")
    service = RuntimeLog(config, project_root=tmp_path, service="worker")
    with lock:
        service.emit("INFO", "first")
        service.emit("INFO", "second")
        assert service.degraded
    service.emit("WARNING", "third")
    assert not service.degraded and service.dropped == 0
    assert [r["operation"] for r in read_logs(tmp_path)] == ["first", "second", "third"]
    service.close()


def test_rotation_total_budget_and_file_ownership(tmp_path, config):
    config.logging.rotation_mb = 0.001
    config.logging.max_total_mb = 0.002
    worker = RuntimeLog(config, project_root=tmp_path, service="worker")
    worker.emit("INFO", "one")
    target = next((tmp_path / "logs").glob("*.jsonl"))
    old = datetime(2020, 1, 1, tzinfo=UTC).timestamp()
    os.utime(target, (old, old))
    personal = target.with_name("personal.log")
    personal.write_text("keep", encoding="utf-8")
    for i in range(12):
        worker.emit("INFO", "write", seq=i, next_action="复核结果" * 18)
    rows = read_logs(tmp_path)
    assert rows and all(row["operation"] == "write" for row in rows)
    assert max(row["seq"] for row in rows) == 11
    sizes = [p.stat().st_size for p in target.parent.glob("*.jsonl")]
    assert len(sizes) > 1 and max(sizes) <= 1000 and sum(sizes) <= 2000
    assert personal.read_text(encoding="utf-8") == "keep"
    worker.emit("ERROR", "large", next_action="超大日志" * 2000)
    worker.close()
    assert any(r.get("truncated") for r in read_logs(tmp_path))


def test_foreign_file_with_matching_name_is_never_modified(tmp_path, config):
    folder = tmp_path / "logs"
    folder.mkdir()
    foreign = folder / "pickpilot-user.jsonl"
    foreign.write_text("keep", encoding="utf-8")
    old = datetime(2020, 1, 1, tzinfo=UTC).timestamp()
    os.utime(foreign, (old, old))
    log = RuntimeLog(config, project_root=tmp_path, service="worker")
    log.emit("INFO", "one")
    log.close()
    assert not log.degraded
    collision = RuntimeLog(config, project_root=tmp_path, service="user")
    collision.emit("WARNING", "two")
    collision.close()
    assert collision.degraded and collision.dropped == 1
    assert foreign.read_text(encoding="utf-8") == "keep"


def write_batch(config, tmp_path, start):
    # 独立入口便于 Windows 使用 spawn 创建子进程，只传测试用配置和临时目录。
    log = RuntimeLog(config, project_root=tmp_path, service="worker")
    for i in range(start, start + 5):
        log.emit("INFO", "work", seq=i)
    log.close()
    assert not log.degraded and not log.dropped


@pytest.mark.parametrize("executor", [ThreadPoolExecutor, ProcessPoolExecutor])
def test_concurrent_instances_preserve_complete_records(tmp_path, config, executor):
    config.logging.lock_timeout_seconds = 5
    config.logging.rotation_mb = 0.002
    with executor(max_workers=2) as pool:
        futures = [pool.submit(write_batch, config, tmp_path, start) for start in (0, 5, 10, 15)]
        for future in futures:
            future.result(timeout=30)
    assert sorted(r["seq"] for r in read_logs(tmp_path)) == list(range(20))
