"""档案功能只使用本地 SQLite、临时目录和合成资料。"""

import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.config import ConfigSnapshot, ProjectConfig
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import TraceError
from pickpilot.core.models import EvidenceRecord, ResearchRun
from pickpilot.core.observability import archive as api
from pickpilot.core.observability import archive_files
from pickpilot.core.observability.archive import Archive
from pickpilot.core.observability.events import append_event, set_diagnostics
from pickpilot.core.repositories import (
    EvidenceRepository,
    PriceRepository,
    ProductRepository,
    RunRepository,
)
from pickpilot.core.storage.models import FileRecord
from pickpilot.core.tasks.models import AttemptStatus, ResearchTask, TaskAttempt, TaskStatus

type Sessions = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.asyncio


@pytest.fixture
def config(config_snapshot: ConfigSnapshot) -> ProjectConfig:
    cfg = config_snapshot.config
    cfg.logging.diagnostic_body_scope = "both"
    cfg.logging.diagnostic_retention_days = 1
    cfg.logging.trace_retention_days = 7
    cfg.logging.export_retention_days = 7
    cfg.logging.export_max_mb = 10
    cfg.storage.export_dir = ".pickpilot/exports"
    return cfg


@pytest.fixture
def archive(sessions: Sessions, config: ProjectConfig, tmp_path: Path) -> Archive:
    return Archive(sessions, config, project_root=tmp_path)


def _text(folder: Path, name: str) -> str:
    return (folder / name).read_text(encoding="utf-8")


async def test_export_redacts_and_groups_calls(
    archive: Archive, sessions: Sessions, case_id: UUID, run_id: UUID, config: ProjectConfig
) -> None:
    model, tool = uuid4(), uuid4()
    async with sessions.begin() as session:
        product = await ProductRepository(session).add(
            case_id, run_id, name="清扫机", details={"型号": "S5", "raw": "隐私"}
        )
        price = await PriceRepository(session).add(
            case_id,
            run_id,
            product_id=product.id,
            amount=Decimal("1299"),
            currency="CNY",
            source="示例店",
            checked_at=utcnow(),
            conditions={"备注": "隐私"},
        )
        evidence = await EvidenceRepository(session).add(
            case_id,
            run_id,
            source="https://demo.invalid/?k=隐私",
            product_id=product.id,
            price_id=price.id,
            observed_at=utcnow(),
            details={"summary": "第 2 遍吸净", "raw": "隐私"},
        )
        await set_diagnostics(session, run_id, config, scope="both", authorized=True)
        first = await append_event(
            session,
            run_id,
            "model.request",
            "started",
            call_id=model,
            details={"evidence_ids": [str(evidence.id)]},
            body={"messages": ["对比长毛", "Bearer hidden"]},
            config=config,
            body_allowed=True,
        )
        await append_event(
            session,
            run_id,
            "model.response",
            "ok",
            call_id=model,
            body_allowed=True,
            body={"response": {"text": "调用工具", "reasoning": "隐私"}},
            config=config,
        )
        await append_event(
            session,
            run_id,
            "tool.result",
            "ok",
            call_id=tool,
            parent_call_id=model,
            details={"evidence_ids": [str(evidence.id)]},
            body={"result": {"summary": "耗时 40 秒", "password": "隐私"}},
            body_allowed=True,
            config=config,
        )
        await append_event(session, run_id, "decision.note", "ok", details={"reason": "无关决策"})
        run = await session.get(ResearchRun, run_id)
        assert run
        run.result = {"recommendation": "选 B", "raw": "隐私"}
        run.config_snapshot = {"version": 1, "api_key": "隐私"}
    view = await archive.show(run_id, evidence_id=evidence.id)
    assert "清扫机" in view and "S5" in view and "历史报价" in view and "1299" in view
    assert "无关决策" not in view and "调用工具" in view and "第 2 遍吸净" in view
    folder = await archive.export(run_id)
    assert {p.name for p in folder.iterdir()} == {
        "events.jsonl",
        "interactions.jsonl",
        "evidence.json",
        "report.md",
        "config.redacted.json",
        "manifest.json",
    }
    combined = "\n".join(p.read_text(encoding="utf-8") for p in folder.iterdir())
    assert "隐私" not in combined and "Bearer hidden" not in combined
    assert "比较地面清洁效果" not in combined
    assert "选 B" in combined and "耗时 40 秒" in combined
    assert json.loads(_text(folder, "config.redacted.json"))["api_key"] == "[REDACTED]"
    assert json.loads(_text(folder, "evidence.json"))[0]["id"] == str(evidence.id)
    assert json.loads(_text(folder, "manifest.json"))["body_from_seq"] == first.seq
    interaction = json.loads(_text(folder, "interactions.jsonl"))
    assert interaction["call_id"] == str(model)
    assert [e["call_id"] for e in interaction["events"]] == [str(model), str(model), str(tool)]
    events = [json.loads(s) for s in _text(folder, "events.jsonl").splitlines()]
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    async with sessions.begin() as session:
        await set_diagnostics(session, run_id, config, scope="off", authorized=False)
    assert "耗时 40 秒" not in await archive.show(run_id)
    await archive.purge_run(run_id)
    assert not folder.exists()


async def test_pending_and_failed_tasks(
    archive: Archive, sessions: Sessions, run_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 已发出请求就断电。原始请求号、回执均不向报告暴露，仍保留执行尝试 ID 供定位。
    now = utcnow()
    async with sessions.begin() as session:
        pending = ResearchTask(
            run_id=run_id,
            kind="lookup",
            idempotency_key="p",
            priority=0,
            media=False,
            paid=True,
            retry_safe=False,
            status=TaskStatus.PENDING_RECONCILIATION,
            attempt_count=1,
        )
        failed = ResearchTask(
            run_id=run_id,
            kind="review",
            idempotency_key="f",
            priority=0,
            media=False,
            paid=False,
            retry_safe=True,
            status=TaskStatus.FAILED,
            error_code="not_found",
        )
        session.add_all([pending, failed])
        await session.flush()
        attempt = TaskAttempt(
            task_id=pending.id,
            number=1,
            worker_id="anonymous",
            started_at=now,
            heartbeat_at=now,
            deadline_at=now + timedelta(minutes=5),
            finished_at=now,
            dispatched_at=now,
            request_id="敏感请求号",
            status=AttemptStatus.PENDING_RECONCILIATION,
        )
        session.add(attempt)
    monkeypatch.setattr(
        api,
        "cost_summary",
        AsyncMock(
            return_value={
                "pending": 1,
                "input_tokens": None,
                "output_tokens": 0,
                "actual": None,
                "estimated": "0.04",
            }
        ),
    )
    report = await archive.show(run_id)
    assert "待核账 1" in report and "存在失败任务" in report
    assert "输入 Token 未知" in report and "输出 Token 0" in report
    assert "实付 未知" in report and "估算 0.04" in report
    assert str(attempt.id) in report and "敏感请求号" not in report


async def test_revoked_file_hidden_on_export(
    archive: Archive, sessions: Sessions, case_id: UUID, run_id: UUID, config: ProjectConfig
) -> None:
    now = utcnow()
    async with sessions.begin() as session:
        file = FileRecord(
            case_id=case_id,
            run_id=run_id,
            byte_length=1,
            content_hash="0" * 64,
            scope_hash="a" * 64,
            expires_at=now + timedelta(days=1),
            revoked_at=now,
        )
        session.add(file)
        await session.flush()
        e = EvidenceRecord(
            case_id=case_id,
            run_id=run_id,
            file_id=file.id,
            source="附件来源",
            observed_at=now,
            details={"summary": "附件摘要"},
        )
        session.add(e)
        await session.flush()
        call_id = uuid4()
        await set_diagnostics(session, run_id, config, scope="model", authorized=True)
        await append_event(
            session,
            run_id,
            "model.request",
            "ok",
            call_id=call_id,
            details={"evidence_id": str(e.id), "summary": "附件内容"},
            body={"messages": ["附件副本"]},
            body_allowed=True,
            config=config,
        )
        await append_event(
            session,
            run_id,
            "model.response",
            "ok",
            call_id=call_id,
            body={"response": "附件回显"},
            body_allowed=True,
            config=config,
        )
        run = await session.get(ResearchRun, run_id)
        assert run
        run.result = {"evidence_ids": [str(e.id)], "reason": "附件结论"}
    folder = await archive.export(run_id)
    assert "附件" not in "\n".join(p.read_text(encoding="utf-8") for p in folder.iterdir())
    assert json.loads(_text(folder, "evidence.json"))[0]["state"] == "revoked"
    assert "部分证据已撤权" in _text(folder, "report.md")


async def test_case_index_and_purge_boundaries(
    archive: Archive,
    run_id: UUID,
    case_id: UUID,
    sessions: Sessions,
    config_snapshot: ConfigSnapshot,
) -> None:
    async with sessions.begin() as session:
        second = await RunRepository(session).create(
            case_id, inputs={"需求": "私人预算"}, config=config_snapshot
        )
        first = await session.get(ResearchRun, run_id)
        assert first
        first.result = {"recommendation": "选 A"}
        second.result = {"recommendation": "选 B"}
    # 两次导出不应覆盖彼此，撤回第一轮时单独导出的第二轮仍然有效。
    bundle, single = await asyncio.gather(archive.export_case(case_id), archive.export(second.id))
    index = _text(bundle, "index.md")
    for revision, run in enumerate([run_id, second.id], 1):
        link = f"{revision}/{run}/report.md"
        assert link in index and (bundle / link).is_file()
    assert "私人预算" not in index and "选 A" in index and "选 B" in index
    note = bundle / "note.md"
    note.write_text("用户笔记", encoding="utf-8")
    await archive.purge_run(run_id)
    assert note.is_file() and not (bundle / "index.md").exists()
    assert (single / "report.md").is_file()


async def test_export_expiry_uses_body_deadline(
    archive: Archive,
    sessions: Sessions,
    run_id: UUID,
    config: ProjectConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with sessions.begin() as session:
        await set_diagnostics(session, run_id, config, scope="tool", authorized=True)
        await append_event(
            session,
            run_id,
            "tool.result",
            "ok",
            body={"result": "测试文字内容"},
            body_allowed=True,
            config=config,
        )
    folder = await archive.export(run_id)
    assert "测试文字内容" in _text(folder, "report.md")
    assert await archive.cleanup_expired() == 0
    future = utcnow() + timedelta(days=2)
    monkeypatch.setattr(archive_files, "utcnow", lambda: future)
    assert await archive.cleanup_expired() == 1
    assert not folder.exists()
    assert await archive.cleanup_expired() == 0


async def test_invalid_id_and_directory(
    archive: Archive, run_id: UUID, config: ProjectConfig
) -> None:
    with pytest.raises(TraceError, match="未找到"):
        await archive.show(run_id, evidence_id=uuid4())
    with pytest.raises(TraceError, match="找不到"):
        await archive.show(uuid4())
    with pytest.raises(TraceError, match="没有可导出"):
        await archive.export_case(uuid4())
    config.storage.export_dir = "../other"
    with pytest.raises(TraceError, match="相对目录"):
        await archive.export(run_id)


async def test_export_interrupted_and_full(
    archive: Archive, run_id: UUID, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / ".pickpilot" / "exports"
    original = Path.write_text

    def write(path: Path, *args: Any, **kwargs: Any) -> int:
        if path.name == "events.jsonl":
            raise OSError("私人目录")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "write_text", write)
        with pytest.raises(TraceError, match="剩余空间") as exc:
            await archive.export(run_id)
        assert "私人目录" not in str(exc.value)
    assert not any(p.is_dir() for p in base.iterdir())
    valid = await archive.export(run_id)
    monkeypatch.setattr(api, "_jsonl", lambda _: "测" * 1_800_000)
    with pytest.raises(TraceError, match="容量"):
        await archive.export(run_id)
    assert (valid / "manifest.json").is_file()


async def test_expired_diagnostics_rejected_before_write(
    archive: Archive, run_id: UUID, config: ProjectConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 模拟读取时间线后授权刚到期的情况，不能依赖查询时的判断来发布正文。
    old = (utcnow() - timedelta(seconds=1)).isoformat()
    event = {
        "id": str(uuid4()),
        "seq": 1,
        "kind": "tool.result",
        "occurred_at": old,
        "status": "ok",
        "body": {"result": "不许导出"},
        "body_state": "captured",
        "body_expires_at": old,
    }
    monkeypatch.setattr(api, "timeline", AsyncMock(return_value=[event]))
    folder = await archive.export(run_id)
    line = json.loads(_text(folder, "events.jsonl"))
    assert line["body"] is None and line["body_state"] == "unavailable"
    assert "不许导出" not in _text(folder, "report.md")


async def test_cleanup_ignores_unowned_directories(archive: Archive, tmp_path: Path) -> None:
    base = tmp_path / ".pickpilot" / "exports"
    fake = base / f".pickpilot-{uuid4().hex}.tmp"
    fake.mkdir(parents=True)
    note = fake / "report.md"
    note.write_text("用户已有内容", encoding="utf-8")
    (fake / ".pickpilot-export.json").write_text("{}", encoding="utf-8")
    await archive.purge_run(uuid4())
    assert await archive.cleanup_expired() == 0
    assert note.read_text(encoding="utf-8") == "用户已有内容"
