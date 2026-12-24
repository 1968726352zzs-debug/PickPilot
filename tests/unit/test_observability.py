"""用虚构请求贯穿 Worker、模型、工具、账本和本地档案。所有发送动作均为内存函数。"""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import update

from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import BillingError, TraceError
from pickpilot.core.models import RunStatus
from pickpilot.core.observability import cli
from pickpilot.core.observability.events import append_event, cleanup_events, timeline
from pickpilot.core.observability.gateway import Call, CallResult
from pickpilot.core.observability.models import RunEvent
from pickpilot.core.observability.tracing import current, span
from pickpilot.core.services import ResearchServices
from pickpilot.core.tasks import TaskSpec, TaskStatus
from pickpilot.main import main


@pytest.fixture
def services(sessions, config_snapshot, tmp_path):
    config = config_snapshot.config
    config.logging.diagnostic_body_scope = "both"
    config.logging.diagnostic_retention_days = 1
    config.logging.diagnostic_body_bytes = 256
    config.budget.currency = "CNY"
    config.budget.max_cost_per_call = 0.4
    config.budget.max_cost_per_run = 1.0
    config.budget.pricing_version = "test"
    service = ResearchServices(sessions, ConfigSnapshot(1, config), project_root=tmp_path)
    yield service
    service.log.close()


def request(key, **options):
    return Call(
        **(
            dict(
                kind="tool",
                name="查价",
                provider="sample",
                request_id=key,
                currency="CNY",
                estimate=Decimal("0"),
                pricing_version="test",
            )
            | options
        )
    )


async def read(services, run_id):
    async with services.sessions() as session:
        return await timeline(session, run_id, services.snapshot.config)


@pytest.mark.asyncio
async def test_model_tool_worker_and_reverse_lookup(services, case_id, run_id, tmp_path):
    # 通过真实 Worker 驱动两层调用，检查上下文关联和按证据回看。
    await services.archive.diagnostics(run_id, scope="model", authorized=True)
    model = request("step-1", kind="model", name="对比", tools=("查价",))

    async def tool():
        async with services.transaction() as work:
            item = await work.evidence.add(
                case_id,
                run_id,
                source="模拟商店",
                observed_at=utcnow(),
                details={"summary": "相同规格便宜 20 元"},
            )
        return CallResult(
            value={"price": 900}, amount=Decimal(0), evidence_ids=(item.id,), result_ref=item.id
        )

    async def ask():
        out = await services.calls.invoke(
            run_id,
            request("lookup"),
            tool,
            authorized=True,
            request={"arguments": {"keyword": "不应保存的关键词"}},
            body_allowed=True,
        )
        return CallResult(
            value={"content": "选择 A", "reasoning": "PRIVATE_THOUGHT"},
            amount=Decimal(0),
            summary="满足预算",
            input_tokens=12,
            output_tokens=5,
            first_token_ms=16,
            evidence_ids=(out.result_ref,),
            result_ref=out.result_ref,
        )

    async def handler(ctx):
        out = await services.calls.invoke(
            run_id,
            model,
            ask,
            authorized=True,
            body_allowed=True,
            request={"messages": [{"content": "比较清洁效果", "cookie": "PRIVATE_COOKIE"}]},
        )
        return str(out.result_ref)

    task_id = await services.tasks.enqueue(TaskSpec(run_id, "compare", "sample"))
    assert await services.worker("local", {"compare": handler}).run_once()
    task = await services.tasks.get(task_id)
    assert task.status == TaskStatus.SUCCEEDED
    events = await read(services, run_id)
    calls = [e for e in events if e["kind"] in ("model.request", "tool.request")]
    first, second = calls
    assert first["call_id"] == second["parent_call_id"] == str(model.call_id)
    assert first["span_id"] == second["parent_span_id"]
    assert first["trace_id"] == second["trace_id"] == events[-1]["trace_id"]
    assert first["task_id"] == str(task_id) and second["attempt_id"] == first["attempt_id"]
    assert first["body_state"] == "captured" and second["body_state"] == "omitted"
    assert current(run_id) is None
    costs = await services.ledger.summary(run_id)
    assert (costs["input_tokens"], costs["output_tokens"]) == (12, 5)
    report = await services.archive.show(run_id, evidence_id=UUID(task.result_ref))
    assert "model.request" in report and "tool.response" in report
    folder = await services.archive.export(run_id)
    contents = "".join(p.read_text(encoding="utf-8") for p in folder.iterdir())
    assert (
        "比较清洁效果" in contents
        and "PRIVATE_" not in contents
        and "不应保存的关键词" not in contents
    )
    assert len((folder / "interactions.jsonl").read_text(encoding="utf-8").splitlines()) == 1
    log = next(tmp_path.rglob("pickpilot-research.jsonl"))
    assert (
        json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["trace_id"]
        == first["trace_id"]
    )
    await services.archive.diagnostics(run_id, scope="off")
    assert not folder.exists()
    assert all(e["body"] is None for e in await read(services, run_id))


@pytest.mark.asyncio
async def test_permission_default_off_truncation_and_expiry(services, run_id, config_snapshot):
    # 仅允许一个来源、正文超长、授权过期和重新开启互相独立。
    with pytest.raises(TraceError):
        await services.archive.diagnostics(run_id, scope="model")
    config = services.snapshot.config

    async def write(*, allowed=True, value="safe"):
        async with services.sessions.begin() as session:
            return await append_event(
                session,
                run_id,
                "model.request",
                "sent",
                config=config,
                body_allowed=allowed,
                body={"messages": [value]},
            )

    assert (await write()).body_state == "omitted"
    await services.archive.diagnostics(run_id, scope="model", authorized=True)
    assert (await write(allowed=False)).body_state == "omitted"
    assert (await write(value="样品" * 256)).body_state == "truncated"
    stored = await write()
    assert stored.body_state == "captured"
    async with services.sessions.begin() as session:
        await session.execute(
            update(RunEvent)
            .where(RunEvent.id == stored.id)
            .values(body_expires_at=utcnow() - timedelta(seconds=1))
        )
    assert (await read(services, run_id))[-1]["body_state"] == "expired"
    await cleanup_events(services.sessions, config)
    async with services.sessions() as session:
        assert (await session.get(RunEvent, stored.id)).body is None
    await write()
    await services.archive.diagnostics(run_id, scope="both", authorized=True)
    assert not any(e["body"] for e in await read(services, run_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["empty", "filtered", "truncated", "interrupted"])
async def test_distinct_responses_and_denied_tool(services, run_id, status):
    # 模型提议需另行授权。接口返回空和被规则过滤要能分别排查。
    send = AsyncMock(
        return_value=CallResult(amount=Decimal(0), status=status, reason_code="fixture")
    )
    call = request("review")
    with pytest.raises(BillingError):
        await services.calls.invoke(run_id, call, send, authorized=False)
    send.assert_not_awaited()
    await services.calls.invoke(run_id, replace(call, call_id=uuid4()), send, authorized=True)
    send.assert_awaited_once()
    events = await read(services, run_id)
    assert any(e["kind"] == "tool.denied" for e in events)
    assert events[-1]["status"] == status and events[-1]["details"]["reason_code"] == "fixture"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError("PRIVATE_REPLY"), None])
async def test_paid_worker_without_receipt_stops_replay(services, run_id, tmp_path, failure):
    # 网络异常和已返回结果但金额未知，都必须保留占用，不自动重发。
    send = AsyncMock(side_effect=failure, return_value=CallResult(value="收到内容", amount=None))
    call = request("shared-video", estimate=Decimal("0.1"))

    async def handler(ctx):
        out = await services.calls.invoke(run_id, call, send, authorized=True, lease=ctx.lease)
        return str(out.receipt_id)

    identifier = await services.tasks.enqueue(
        TaskSpec(run_id, "video", "paid", paid=True, retry_safe=True)
    )
    worker = services.worker("local", {"video": handler})
    assert await worker.run_once() and not await worker.run_once()
    assert (await services.tasks.get(identifier)).status == TaskStatus.PENDING_RECONCILIATION
    [attempt] = await services.tasks.history(identifier)
    [receipt] = await services.ledger.pending(run_id)
    assert attempt.request_id == str(receipt.id)
    assert (await services.calls.invoke(run_id, call, send, authorized=True)).state == "pending"
    await services.ledger.confirm(
        run_id, receipt.id, provider_request_id="billing-id", amount=Decimal("0.08")
    )
    await services.tasks.reconcile(
        identifier, attempt.id, receipt_ref=str(receipt.id), result_ref="video-file"
    )
    assert (await services.calls.invoke(run_id, call, send, authorized=True)).state == "confirmed"
    send.assert_awaited_once()
    assert (await services.ledger.summary(run_id))["actual"] == "0.08"
    assert "PRIVATE_REPLY" not in str(await read(services, run_id))
    assert "PRIVATE_REPLY" not in next(tmp_path.rglob("pickpilot-research.jsonl")).read_text(
        encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_shared_receipt_and_cache_without_second_dispatch(services, run_id):
    send = AsyncMock(return_value=CallResult(amount=Decimal("0.06"), result_ref=uuid4()))

    async def handler(ctx):
        cached = ctx.lease.kind == "cached"
        call = request(
            "cache" if cached else "shared",
            cached_result=uuid4() if cached else None,
            estimate=Decimal("0" if cached else "0.1"),
        )
        out = await services.calls.invoke(run_id, call, send, authorized=True, lease=ctx.lease)
        return str(out.receipt_id)

    worker = services.worker("one", {"video": handler, "cached": handler})
    ids = []
    for i, kind in enumerate(["video", "video", "cached"]):
        ids.append(await services.tasks.enqueue(TaskSpec(run_id, kind, str(i), paid=True)))
        assert await worker.run_once()
    tasks = [await services.tasks.get(i) for i in ids]
    assert all(t.status == TaskStatus.SUCCEEDED for t in tasks)
    assert tasks[0].result_ref == tasks[1].result_ref
    assert (await services.tasks.history(ids[1]))[0].dispatched_at is None
    send.assert_awaited_once()
    assert (await services.ledger.summary(run_id))["cache_hits"] == 1


@pytest.mark.asyncio
async def test_concurrent_sequence_rollback_retention_and_redaction(services, case_id, run_id):
    # 一个写入失败后整笔回滚，多协程为同一轮写事件时不丢号不重号。
    async def write(identifier):
        async with services.sessions.begin() as session:
            return await append_event(
                session,
                run_id,
                "step.analysis",
                "done",
                event_id=identifier,
                details={
                    "reason": "授权范围内",
                    "summary": "cookie=PRIVATE",
                    "unexpected": "PRIVATE",
                    "evidence_ids": [],
                },
            )

    ids = [uuid4() for _ in range(6)]
    rows = await asyncio.gather(*(write(i) for i in ids))
    assert sorted(r.seq for r in rows) == list(range(2, 8))
    assert (await write(ids[0])).seq == rows[0].seq
    with pytest.raises(TraceError):
        async with services.sessions.begin() as session:
            await append_event(session, run_id, "step.changed", "done", event_id=ids[0])
    with pytest.raises(RuntimeError):
        async with services.sessions.begin() as session:
            await append_event(session, run_id, "step.rolled_back", "done")
            raise RuntimeError("模拟异常")
    async with services.transaction() as work:
        run = await work.runs.transition(
            case_id, run_id, status=RunStatus.PARTIAL, checkpoint={"api_key": "PRIVATE", "step": 2}
        )
        assert "PRIVATE" not in str(run.checkpoint) and run.checkpoint["step"] == 2
    events = await read(services, run_id)
    assert events[-1]["seq"] == 8 and "PRIVATE" not in str(events)
    config = services.snapshot.config
    config.logging.trace_max_mb = 0.000001
    await cleanup_events(services.sessions, config)
    assert not await read(services, run_id)
    assert (await write(uuid4())).seq == 9


@pytest.mark.asyncio
async def test_contexts_do_not_cross_runs(run_id):
    with span(run_id, "root") as root:
        with span(uuid4(), "other") as other:
            assert other.parent_span_id is None and other.trace_id != root.trace_id
        assert current(run_id) == root
    assert current(run_id) is None


def test_trace_cli_uses_local_database_only(
    services, run_id, case_id, tmp_path, monkeypatch, capsys
):
    @asynccontextmanager
    async def offline(config):
        yield SimpleNamespace(sessions=services.sessions)

    monkeypatch.setattr(cli, "open_database", offline)
    manager = SimpleNamespace(
        path=tmp_path / "config" / "config.yaml", check=lambda: services.snapshot.config
    )

    def execute(*args):
        return main(["trace", *args], manager=manager)

    assert execute("show", "invalid-PRIVATE") == 1
    assert "PRIVATE" not in capsys.readouterr().err
    assert execute("show", str(run_id)) == 0
    assert str(run_id) in capsys.readouterr().out
    assert execute("costs", str(run_id)) == 0
    assert json.loads(capsys.readouterr().out)["pending"] == 0
    assert execute("diagnostics", str(run_id), "--scope", "both") == 1
    assert execute("diagnostics", str(run_id), "--scope", "model", "--authorize") == 0
    assert execute("export", str(run_id)) == 0
    assert execute("export-case", str(case_id)) == 0
    assert execute("diagnostics", str(run_id), "--scope", "off") == 0
    assert not list(tmp_path.rglob("manifest.json"))


@pytest.mark.asyncio
async def test_reload_limits_future_calls_and_read_access(services, sessions, run_id, tmp_path):
    # 模拟应用持有同一个配置管理器。收紧的权限对下一次请求立即生效，原始配置快照保留。
    manager = SimpleNamespace(current=services.snapshot)
    active = ResearchServices(sessions, services.snapshot, manager=manager, project_root=tmp_path)
    await active.archive.diagnostics(run_id, scope="both", authorized=True)
    send = AsyncMock(return_value=CallResult(value="正文样例", amount=Decimal("0.02")))
    await active.calls.invoke(
        run_id, request("first", estimate=Decimal("0.1")), send, authorized=True, body_allowed=True
    )
    assert "正文样例" in await active.archive.show(run_id)
    limited = services.snapshot.config
    limited.budget.max_cost_per_call = 0
    limited.logging.diagnostic_body_scope = "off"
    manager.current = ConfigSnapshot(2, limited)
    assert "正文样例" not in await active.archive.show(run_id)
    with pytest.raises(BillingError):
        await active.calls.invoke(
            run_id, request("second", estimate=Decimal("0.1")), send, authorized=True
        )
    send.assert_awaited_once()
    assert active.snapshot.version == 1
    active.log.close()


@pytest.mark.asyncio
async def test_invalid_identifiers_and_lease_abort_before_sending(services, run_id):
    async with services.sessions.begin() as session:
        for field in ({"attempt_id": uuid4()}, {"event_id": "invalid"}, {"call_id": "invalid"}):
            with pytest.raises(TraceError):
                await append_event(session, run_id, "task.test", "failed", **field)
    await services.tasks.enqueue(TaskSpec(run_id, "video", "free"))
    lease = await services.tasks.claim("local")
    send = AsyncMock()
    with pytest.raises(BillingError):
        await services.calls.invoke(
            run_id, request("video", estimate=Decimal("0.2")), send, authorized=True, lease=lease
        )
    assert not await services.ledger.pending(run_id)
    with pytest.raises(TraceError):
        await services.calls.invoke(uuid4(), request("video"), send, authorized=True, lease=lease)
    send.assert_not_awaited()


@pytest.mark.parametrize(
    "field",
    [
        "diagnostic_body_bytes",
        "trace_max_mb",
        "diagnostic_max_mb",
        "export_max_mb",
        "lock_timeout_seconds",
        "buffer_size",
    ],
)
def test_new_log_limits_are_positive(config_snapshot, field):
    from pydantic import ValidationError

    from pickpilot.core.config import ProjectConfig

    data = config_snapshot.config.model_dump()
    data["logging"][field] = 0
    with pytest.raises(ValidationError) as info:
        ProjectConfig.model_validate(data)
    assert ("logging", field) in [issue["loc"] for issue in info.value.errors()]
