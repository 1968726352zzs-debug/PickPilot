"""用内存响应和临时 SQLite 验证提示缓存统计，不连接模型或真实数据库。"""

import json
from decimal import Decimal, localcontext
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from pickpilot.core.observability.archive import Archive
from pickpilot.core.observability.events import append_event, prompt_cache_summary, timeline
from pickpilot.core.observability.gateway import Call, CallGateway, CallResult
from pickpilot.core.observability.ledger import CostLedger
from pickpilot.core.observability.runtime import RuntimeLog


def call(key, *, kind="model", **options):
    return Call(
        kind=kind,
        name="离线对比",
        provider="fixture",
        request_id=key,
        currency="CNY",
        estimate=Decimal(0),
        **options,
    )


@pytest.mark.asyncio
async def test_gateway_separates_prompt_cache_from_reused_results(
    sessions, config_snapshot, run_id
):
    config = config_snapshot.config
    ledger = CostLedger(sessions, config.budget)
    gateway = CallGateway(sessions, config, ledger, Mock(spec=RuntimeLog))
    model = call("first", routing={"prompt_cache_mode": "implicit", "prefix": "私有问题"})
    send = AsyncMock(
        return_value=CallResult(
            amount=Decimal(0), input_tokens=80, cached_input_tokens=60, value="私有回答"
        )
    )
    await gateway.invoke(
        run_id, model, send, authorized=True, request={"messages": [{"content": "私有问题"}]}
    )
    # 模型重放和本地命中都不发请求。工具即使携带用量，也不归入提示缓存。
    await gateway.invoke(run_id, model, send, authorized=True)
    await gateway.invoke(run_id, call("cached", cached_result=uuid4()), send, authorized=True)
    send.assert_awaited_once()
    await gateway.invoke(run_id, call("tool", kind="tool"), send, authorized=True)
    async with sessions() as session:
        events = await timeline(session, run_id, config)
    proposal = next(e["details"] for e in events if e["kind"] == "model.proposed")
    assert proposal["prompt_cache_mode"] == "implicit"
    response = next(e["details"] for e in events if e["kind"] == "model.response")
    assert response["cached_input_tokens"] == 60
    assert response["uncached_input_tokens"] == 20
    assert response["cache_hit_ratio"] == 0.75
    assert "cache_hit" not in response
    assert "私有" not in str(events)
    tool = next(e["details"] for e in events if e["kind"] == "tool.response")
    assert "cached_input_tokens" not in tool and "cache_hit_ratio" not in tool
    reuse = [e["details"]["cache_hit"] for e in events if e["kind"] == "model.reuse"]
    assert reuse == [False, True]
    assert prompt_cache_summary(events)["known_responses"] == 1
    costs = await ledger.summary(run_id)
    assert costs["input_tokens"] == 80 and costs["cache_hits"] == 1


@pytest.mark.asyncio
async def test_timeline_weights_only_known_measurements(sessions, config_snapshot, run_id):
    async with sessions.begin() as session:
        proposal = await append_event(
            session, run_id, "model.proposed", "proposed", details={"prompt_cache_mode": "私有前缀"}
        )
        assert "prompt_cache_mode" not in proposal.details
        for fields in (
            {"input_tokens": 10, "cached_input_tokens": 10},
            {"input_tokens": 90, "cached_input_tokens": 0},
            {"input_tokens": 500},
            {"input_tokens": 50, "cached_input_tokens": 51},
            {"cached_input_tokens": 3},
        ):
            # 直接写入的事件也只能保留校验后派生的统计，不能把任意原文混进档案。
            row = await append_event(
                session,
                run_id,
                "model.response",
                "succeeded",
                details=fields
                | {"cache_hit_ratio": "私有前缀", "uncached_input_tokens": "私有前缀"},
            )
            assert "私有前缀" not in str(row.details)
    async with sessions() as session:
        events = await timeline(session, run_id, config_snapshot.config)
    responses = [e["details"] for e in events if e["kind"] == "model.response"]
    assert responses[1]["cache_hit_ratio"] == 0
    assert responses[1]["uncached_input_tokens"] == 90
    for item in responses[2:]:
        assert item.get("cache_hit_ratio") is None and item.get("cached_input_tokens") is None
    assert prompt_cache_summary(iter(events)) == {
        "known_responses": 2,
        "unknown_responses": 3,
        "input_tokens": 100,
        "cached_input_tokens": 10,
        "uncached_input_tokens": 90,
        "cache_hit_ratio": 0.1,
    }


@pytest.mark.parametrize(
    ("total", "cached"),
    [(10, True), (10, -1), (10, "2"), (10, 2.0), (10, 11), (None, 0), (2**63, 1), (True, 0)],
)
def test_invalid_cache_usage_is_unknown(total, cached):
    result = CallResult(input_tokens=total, cached_input_tokens=cached)
    assert result.cached_input_tokens is None
    # 汇总可能读取旧版本导出的时间线，不能信任其预先计算的比例。
    details = {"input_tokens": total, "cached_input_tokens": cached, "cache_hit_ratio": 1}
    summary = prompt_cache_summary([{"kind": "model.response", "details": details}])
    assert summary["unknown_responses"] == 1 and summary["known_responses"] == 0
    assert summary["cached_input_tokens"] is None and summary["cache_hit_ratio"] is None


def test_empty_and_zero_usage_have_distinct_totals():
    empty = prompt_cache_summary([])
    assert empty["known_responses"] == empty["unknown_responses"] == 0
    assert empty["input_tokens"] is None and empty["cache_hit_ratio"] is None
    details = {"input_tokens": 0, "cached_input_tokens": 0}
    zero = prompt_cache_summary([{"kind": "model.response", "details": details}])
    assert zero["known_responses"] == 1
    assert zero["input_tokens"] == zero["cached_input_tokens"] == zero["uncached_input_tokens"] == 0
    assert zero["cache_hit_ratio"] is None


@pytest.mark.asyncio
async def test_explicit_cache_preserves_routing_and_costs_in_archive(
    sessions, config_snapshot, run_id, tmp_path
):
    config = config_snapshot.config
    ledger = CostLedger(sessions, config.budget)
    gateway = CallGateway(sessions, config, ledger, Mock(spec=RuntimeLog))
    routing = {
        "prompt_cache_mode": "explicit",
        "cache_reason": "profitable",
        "cache_ttl": "1h",
        "cache_breakpoints": 2,
        "cache_prefix_tokens": 2048,
        "cache_expected_reuses": 4,
        "cache_waited": False,
    }
    costs = {
        "cache_write_cost": Decimal("0.023"),
        "cache_read_cost": Decimal("0.0009"),
        "estimated_input_cost": Decimal("0.0260000000000000001"),
        "estimated_savings": Decimal("-0.0060000000000000001"),
    }
    send = AsyncMock(
        return_value=CallResult(
            amount=Decimal(0),
            input_tokens=5000,
            cached_input_tokens=2000,
            cache_write_tokens=2300,
            cache_costs=costs | {"prefix": "私有前缀"},
        )
    )
    model = call("mixed", routing=routing | {"cache_key": "私有标识"})
    await gateway.invoke(run_id, model, send, authorized=True)
    async with sessions() as session:
        events = await timeline(session, run_id, config)
    proposal = next(e["details"] for e in events if e["kind"] == "model.proposed")
    response = next(e["details"] for e in events if e["kind"] == "model.response")
    assert routing.items() <= proposal.items()
    assert response["prompt_cache_mode"] == "explicit"
    assert response["uncached_input_tokens"] == 700
    assert response["cache_write_tokens"] == 2300 and response["cache_hit_ratio"] == 0.4
    assert {name: response[name] for name in costs} == {
        name: format(v, "f") for name, v in costs.items()
    }
    assert "私有" not in str(events)

    archive = Archive(sessions, config, project_root=tmp_path)
    folder = await archive.export(run_id)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    report = (folder / "report.md").read_text(encoding="utf-8")
    assert "私有" not in report
    assert "已报告读取 1 次，共 2000 Token" in report and "已报告写入 1 次，共 2300 Token" in report
    assert "预计节省 -0.0060000000000000001" in report
    summary = manifest["prompt_cache"]
    assert summary["input_tokens"] == 5000 and summary["cached_input_tokens"] == 2000
    assert summary["cache_write_tokens"] == 2300 and summary["uncached_input_tokens"] == 700
    assert summary["costs_by_currency"]["CNY"]["estimated_input_cost"] == "0.0260000000000000001"
    # 估算与供应商实付、整次复用保持独立。
    assert manifest["costs"]["actual"] == "0" and manifest["costs"]["cache_hits"] == 0


def explicit_response(total, read, write, **extra):
    return {
        "kind": "model.response",
        "details": {
            "prompt_cache_mode": "explicit",
            "input_tokens": total,
            "cached_input_tokens": read,
            "cache_write_tokens": write,
            **extra,
        },
    }


def test_explicit_partial_measurements_are_not_filled_with_zero():
    events = [
        explicit_response(10, 2, 3),
        explicit_response(90, 0, 0),
        explicit_response(500, 300, None),
        explicit_response(20, None, 6),
        explicit_response(5, 3, 3),
    ]
    summary = prompt_cache_summary(events)
    assert summary["known_responses"] == 2 and summary["unknown_responses"] == 3
    assert summary["cache_hit_ratio"] == 0.02
    assert summary["input_tokens"] == 100 and summary["uncached_input_tokens"] == 95
    assert summary["cached_input_tokens"] == 2 and summary["cache_write_tokens"] == 3
    assert summary["reported_read_tokens"] == 302 and summary["reported_write_tokens"] == 9
    assert summary["cache_read_responses"] == summary["cache_write_responses"] == 2
    assert summary["costs_by_currency"] == {} and summary["unknown_cost_responses"] == 5
    assert prompt_cache_summary([events[2]])["cache_write_responses"] is None
    assert prompt_cache_summary([events[1]])["cache_write_responses"] == 0
    invalid = CallResult(input_tokens=5, cached_input_tokens=3, cache_write_tokens=3)
    assert invalid.cached_input_tokens is None and invalid.cache_write_tokens is None


def test_estimated_costs_are_exact_and_grouped_by_currency():
    costs = {
        "cache_write_cost": "0.015",
        "cache_read_cost": "0.001",
        "estimated_input_cost": "0.023456789012345678901234567891",
        "estimated_savings": "-0.003",
    }
    events = [
        explicit_response(100, 50, 25, currency="CNY", **costs),
        explicit_response(100, 50, 25, currency="CNY", **costs),
        explicit_response(100, 50, 25, currency="USD", **costs),
        explicit_response(100, 50, 25, currency="CNY", cache_read_cost="0.001"),
        explicit_response(100, 50, 25, currency="未知", **costs),
    ]
    with localcontext() as ctx:
        ctx.prec = 4
        summary = prompt_cache_summary(events)
    assert summary["known_cost_responses"] == 3 and summary["unknown_cost_responses"] == 2
    amounts = summary["costs_by_currency"]
    assert amounts["CNY"]["estimated_input_cost"] == "0.046913578024691357802469135782"
    assert amounts["CNY"]["estimated_savings"] == "-0.006"
    assert amounts["USD"] == costs | {"known_responses": 1}
    assert set(amounts) == {"CNY", "USD"}


@pytest.mark.asyncio
async def test_untrusted_cache_values_do_not_reach_event_storage(sessions, run_id):
    async with sessions.begin() as session:
        row = await append_event(
            session,
            run_id,
            "model.proposed",
            "proposed",
            details={
                "cache_reason": "私有内容",
                "cache_waited": 1,
                "cache_ttl": "私有内容",
                "cache_breakpoints": 5,
                "cache_prefix_tokens": True,
                "cache_expected_reuses": -1,
            },
        )
        assert row.details == {}
        row = await append_event(
            session,
            run_id,
            "model.response",
            "succeeded",
            details={
                "prompt_cache_mode": "explicit",
                "input_tokens": 100,
                "cached_input_tokens": 20,
                "cache_costs": {
                    "cache_read_cost": -0.1,
                    "cache_write_cost": Decimal("-1"),
                    "estimated_input_cost": Decimal("NaN"),
                    "estimated_savings": "私有内容",
                },
            },
        )
        assert (
            row.details["cached_input_tokens"] == 20 and row.details["cache_write_tokens"] is None
        )
        assert (
            row.details["cache_hit_ratio"] is None and row.details["uncached_input_tokens"] is None
        )
        for key in (
            "cache_read_cost",
            "cache_write_cost",
            "estimated_input_cost",
            "estimated_savings",
        ):
            assert row.details[key] is None
