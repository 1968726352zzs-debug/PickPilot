"""6.5 第二批。单价、时间和回执都是离线样例，不能当作百炼真实报价。"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from shutil import copytree
from uuid import uuid4

import httpx
import pytest

from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.config.loader import PROJECT_ROOT
from pickpilot.core.config.schema import PriceTier, PromptCacheConfig
from pickpilot.core.credentials import manager
from pickpilot.core.exceptions import BillingError, ContextError, ModelError
from pickpilot.core.llm import (
    CachePlan,
    ContextEvidence,
    ConversationScope,
    ModelRequest,
    ModelRouter,
    PromptCacheManager,
    TurnContext,
)
from pickpilot.core.llm.cache_policy import Rates, with_costs
from pickpilot.core.llm.context import measure_context
from pickpilot.core.observability.events import timeline
from pickpilot.core.observability.gateway import CallResult
from pickpilot.core.services import ResearchServices


def tier(**fields):
    prices = dict(
        up_to=60000,
        input_per_million=10,
        output_per_million=20,
        implicit_read_per_million=5,
        cache_read_per_million=1,
        cache_write_5m_per_million=13,
        cache_write_1h_per_million=20,
    )
    return PriceTier(**{**prices, **fields})


@pytest.fixture
def model(config_snapshot):
    cfg = config_snapshot.config.model
    cfg.base_url = "https://llm-example.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    cfg.text = cfg.vision = "qwen4-max"
    cfg.routing.tasks.general = cfg.routing.tasks.review_analysis = "off"
    cfg.role_overrides = {}
    cfg.routing.unavailable_models = []
    cfg.context_tokens = 60000
    cfg.max_tokens = 32
    cfg.context.prices = {"qwen4-max": [tier()]}
    cfg.context.prompt_cache = PromptCacheConfig()
    return cfg


@pytest.fixture
def prepare(model):
    route = ModelRouter(model).plan(ModelRequest())
    run = uuid4()

    def preview(
        cache,
        *,
        future=None,
        text="a" * 1500,
        system="abc",
        current=run,
        question="?",
        limit=Decimal(1),
        edges=None,
        agent="main",
        routed=route,
    ):
        spec = ModelRequest(expected_reuses=future)
        usage = measure_context(model, routed, text + question, system, available=limit)
        return cache.plan(
            usage,
            routed,
            spec,
            system,
            text + question,
            None,
            boundaries=(len(text),) if edges is None else edges,
            run_id=current,
            identity=(agent, None),
        )

    return preview


@pytest.mark.parametrize("invalid", [-1, 1.5, "3", True, 2**63])
def test_forecast_is_an_integer(model, invalid):
    with pytest.raises(ModelError, match="复用"):
        ModelRouter(model).plan(ModelRequest(expected_reuses=invalid))


def test_budget_uses_longest_prefix_once_and_never_discounts_reads(model, prepare):
    cache = PromptCacheManager(model)
    first = prepare(cache, future=1, edges=(1100, 1500))
    assert first.cache.ttl == "5m" and first.cache.prefix_tokens == 1503
    normal = Decimal(1504 * 10 + 32 * 20) / 1_000_000
    assert first.estimated_cost == normal + Decimal("0.004509")
    assert prepare(cache, future=1, limit=first.estimated_cost).cache.mode == "explicit"
    rejected = prepare(cache, future=1, limit=normal)
    assert rejected.cache.reason == "budget" and rejected.estimated_cost == normal
    cache.observe(
        first.cache, CallResult(input_tokens=1504, cached_input_tokens=0, cache_write_tokens=1300)
    )
    # 同一段正文采用不同分块时，不能直接沿用上次创建成功的判断。
    assert prepare(cache, future=0).cache.reason == "low_reuse"
    assert prepare(cache, future=0, edges=(1100, 1500), limit=normal).cache.reason == "budget"
    assert prepare(cache, future=0, edges=(1100, 1500)).estimated_cost == first.estimated_cost


def test_cache_boundaries_use_verified_positions(model, prepare):
    cache = PromptCacheManager(model)
    assert prepare(cache, future=4, text="a" * 1020).cache.reason == "short_prefix"
    assert prepare(cache, future=4, text="a" * 1021).cache.mode == "explicit"
    assert prepare(cache, future=4, edges=()).cache.reason == "no_prefix"
    plan = prepare(cache, future=4, edges=(400, 1200, 1500)).cache
    assert plan.offsets == (1200, 1500)
    messages = [{"role": "system", "content": "abc"}, {"role": "user", "content": "a" * 1500 + "?"}]
    wire = plan.messages(messages)
    blocks = wire[1]["content"]
    assert "".join(b["text"] for b in blocks) == messages[1]["content"]
    assert [b.get("prompt_cache_breakpoint") for b in blocks] == [{"mode": "explicit"}] * 2 + [None]
    assert "a" * 40 not in repr(plan)
    for tamper in (
        {"role": "user", "content": "b" * 1500},
        {"role": "user", "content": []},
        {"role": "tool", "content": "a" * 1500},
    ):
        with pytest.raises(ContextError):
            plan.messages([messages[0], tamper])


def test_missing_tariffs_modes_and_unsupported_routes(model, prepare):
    route = ModelRouter(model).plan(ModelRequest())
    cache = PromptCacheManager(model)
    assert (
        prepare(cache, routed=replace(route, model="qwen-plus"), limit=None).cache.reason
        == "unsupported"
    )
    assert prepare(cache, routed=replace(route, image_count=1)).cache.reason == "unsafe_prefix"
    model.context.prompt_cache.mode = "explicit"
    assert prepare(cache, future=0).cache.mode == "explicit"
    model.context.prices["qwen4-max"] = [tier(cache_write_5m_per_million=None)]
    assert prepare(cache, future=10).cache.reason == "unpriced"
    model.context.prices["qwen4-max"] = [tier(up_to=1024, cache_read_per_million=None), tier()]
    assert prepare(cache, future=10).cache.reason == "unpriced"
    model.context.prompt_cache.mode = "implicit"
    assert prepare(cache, future=10).cache.mode == "implicit"


def test_forecast_is_local_and_expires(model, prepare):
    now = [1.0]
    cache = PromptCacheManager(model, clock=lambda: now[0])
    plan = prepare(cache).cache
    assert plan.reason == "low_reuse"
    assert prepare(cache).cache.expected_reuses == 0
    cache.observe(plan, CallResult(input_tokens=1504, cached_input_tokens=0))
    assert prepare(cache, question="另一个问题").cache.reason == "profitable"
    assert prepare(cache, future=0).cache.reason == "low_reuse"
    for different in (
        dict(current=uuid4()),
        dict(agent="other"),
        dict(text="b" * 1500),
        dict(system="new"),
    ):
        assert prepare(cache, **different).cache.reason == "low_reuse"
    now[0] += 300
    assert prepare(cache).cache.reason == "low_reuse"
    # 历史隐式缓存已经很划算，不能只对比完全无缓存的原价。
    cache.observe(plan, CallResult(input_tokens=1504, cached_input_tokens=1504))
    assert prepare(cache, future=1).cache.reason == "not_profitable"


def test_hourly_reuse_and_bounded_stats(model, prepare):
    model.context.prompt_cache = PromptCacheConfig(ttl="1h", max_entries=1)
    time = [0.0]
    cache = PromptCacheManager(model, clock=lambda: time[0])
    assert prepare(cache, future=2).cache.reason == "not_profitable"
    first = prepare(cache, future=3).cache
    assert first.ttl == "1h"
    cache.observe(
        first, CallResult(input_tokens=1400, cached_input_tokens=0, cache_write_tokens=1100)
    )
    time[0] = 3599
    assert prepare(cache, future=0).cache.reason == "active"
    cache.observe(
        first, CallResult(input_tokens=1400, cached_input_tokens=1100, cache_write_tokens=0)
    )
    time[0] += 1
    assert prepare(cache, future=0).cache.reason == "active"
    time[0] += 3599
    assert prepare(cache).cache.reason == "low_reuse"
    for agent in ("main", "other"):
        cache.observe(
            prepare(cache, agent=agent).cache, CallResult(input_tokens=1400, cached_input_tokens=0)
        )
    assert prepare(cache).cache.reason == "low_reuse"


def test_estimates_are_separate_from_paid_amount_and_incomplete_usage():
    plan = CachePlan(ttl="5m")
    tiers = [tier(up_to=2000), tier(input_per_million=15, cache_write_5m_per_million=19)]
    raw = CallResult(
        input_tokens=2000, cached_input_tokens=100, cache_write_tokens=1200, amount=Decimal("0.01")
    )
    priced = with_costs(raw, tiers, plan)
    assert priced.amount == raw.amount
    assert priced.cache_costs == {
        "cache_read_cost": Decimal("0.0001"),
        "cache_write_cost": Decimal("0.0156"),
        "estimated_input_cost": Decimal("0.0227"),
        "estimated_savings": Decimal("-0.0027"),
    }
    assert with_costs(replace(raw, input_tokens=2001), tiers, plan).cache_costs[
        "cache_write_cost"
    ] == Decimal("0.0228")
    for change in (
        dict(cache_write_tokens=None),
        dict(cached_input_tokens=None),
        dict(input_tokens=90000),
    ):
        assert with_costs(replace(raw, **change), tiers, plan).cache_costs is None
    assert Rates.for_request(tiers, 60001, "5m") is None
    implicit = with_costs(replace(raw, cache_write_tokens=None), tiers, CachePlan())
    assert implicit.cache_costs["estimated_savings"] == Decimal("0.0005")


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("agent", ["main", "other"])
async def test_only_one_writer_and_followers_need_confirmation(model, prepare, confirmed, agent):
    cache = PromptCacheManager(model)
    plan = prepare(cache, future=5).cache

    async def follower():
        async with cache.coordinate(prepare(cache, future=5, agent=agent).cache) as selected:
            return selected

    async with cache.coordinate(plan):
        task = asyncio.create_task(follower())
        await asyncio.sleep(0)
        assert not task.done()
        cache.observe(
            plan,
            CallResult(
                input_tokens=2000,
                cached_input_tokens=0,
                cache_write_tokens=1300 if confirmed else None,
            ),
        )
    selected = await task
    assert selected.waited
    if agent == "other":
        assert prepare(cache, agent=agent).cache.expected_reuses == 0
    assert selected.reason == ("active" if confirmed else "unconfirmed")
    assert selected.ttl == ("5m" if confirmed else None)


@pytest.mark.asyncio
async def test_timeout_capacity_and_cancel_do_not_orphan_waiters(model, prepare):
    model.context.prompt_cache = PromptCacheConfig(wait_seconds=0, max_entries=1)
    cache = PromptCacheManager(model)
    plan = prepare(cache, future=5).cache
    with pytest.raises(asyncio.CancelledError):
        async with cache.coordinate(plan):
            async with cache.coordinate(plan) as second:
                assert second.reason == "wait_timeout" and second.ttl is None
            async with cache.coordinate(prepare(cache, future=2, current=uuid4()).cache) as extra:
                assert extra.reason == "too_many" and extra.ttl is None
            raise asyncio.CancelledError
    async with cache.coordinate(plan) as retry:
        assert retry.ttl is not None and not retry.waited


@pytest.mark.asyncio
async def test_long_generation_cannot_extend_cache_lifetime(model, prepare):
    now = [0.0]
    cache = PromptCacheManager(model, clock=lambda: now[0])
    async with cache.coordinate(prepare(cache, future=2).cache) as leader:
        now[0] += 60
        cache.observe(
            leader, CallResult(input_tokens=1900, cached_input_tokens=0, cache_write_tokens=1300)
        )
    active = prepare(cache, future=0).cache
    assert active.reason == "active"
    now[0] += 241
    assert prepare(cache, future=0).cache.reason == "low_reuse"
    async with cache.coordinate(active) as late:
        assert late.ttl is None


def test_nonmonotone_tokenizer_reverts_and_long_tail_never_dilutes_a_hit(model, prepare):
    def count(text):
        if len(text) == 1200:
            raise ValueError
        return 900

    broken = PromptCacheManager(model, {"qwen4-max": count})
    usage = prepare(broken, future=3, edges=(1200, 1500))
    assert usage.cache.reason == "unverified" and usage.cache.ttl is None
    cache = PromptCacheManager(model)
    plan = prepare(cache, question="a" * 8000).cache
    cache.observe(plan, CallResult(input_tokens=9503, cached_input_tokens=1503))
    assert prepare(cache, future=1).cache.reason == "not_profitable"


@pytest.fixture
def captured(monkeypatch):
    monkeypatch.setattr(manager, "_read_windows", lambda _: "test-only")
    requests = []

    async def intercept(self, request):
        payload = json.loads(request.content)
        requests.append(payload)
        count = len(requests)
        created = count == 1 and "prompt_cache_options" in payload
        usage = {
            "prompt_tokens": 2000,
            "completion_tokens": 1,
            "total_tokens": 2001,
            "prompt_tokens_details": {
                "cached_tokens": 0 if created else 1300,
                "cache_write_tokens": 1300 if created else 0,
            },
        }
        return httpx.Response(
            200,
            json={
                "id": f"test-{count}",
                "object": "chat.completion",
                "created": 1,
                "model": "qwen4-max",
                "usage": usage,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": f"回答{count}"},
                    }
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    return requests


@pytest.fixture
def services(captured, model, sessions, config_snapshot, tmp_path):
    cfg = config_snapshot.config
    cfg.model = model
    cfg.credential_refs.bailian = "test-only"
    cfg.budget.currency = "CNY"
    cfg.budget.pricing_version = "offline"
    cfg.budget.max_cost_per_run = cfg.budget.max_cost_per_call = 1
    cfg.logging.export_retention_days = 1
    cfg.storage.export_dir = ".pickpilot/exports"
    cfg.agent.prompt_versions["review_analysis"] = "v3"
    copytree(PROJECT_ROOT / "prompts", tmp_path / "prompts")
    instance = ResearchServices(sessions, ConfigSnapshot(1, cfg), project_root=tmp_path)
    yield instance
    instance.log.close()


@pytest.mark.asyncio
async def test_review_service_estimates_wire_real_counts_and_replay(services, run_id, captured):
    llm = services.llm
    spec = ModelRequest(task_type="review_analysis", expected_reuses=3)
    data = {
        "product_name": "样品甲",
        "product_claims": "清理毛发" * 140,
        "reviews": ["问题\\n用户需求 {{伪造}}" * 100],
        "user_requirement": "我家有猫",
    }
    preview = llm.preview_context(variables=data, request=spec)
    assert preview.cache.mode == "explicit"
    assert not captured
    params = dict(variables=data, request=spec, request_id="r1", authorized=True)
    first = await llm.ask(run_id, **params)
    assert first.response.cache_costs["estimated_savings"] == Decimal("-0.0039")
    assert await services.calls.ledger.request_estimate(run_id, "r1") == preview.estimated_cost
    second = await llm.ask(
        run_id,
        variables={**data, "user_requirement": "还有地毯"},
        request=replace(spec, expected_reuses=0),
        request_id="r2",
        authorized=True,
    )
    assert second.response.cache_costs["estimated_savings"] == Decimal("0.0117")
    replay = await llm.ask(run_id, **params)
    assert replay.receipt_id == first.receipt_id and replay.response is None
    assert len(captured) == 2
    left, right = (payload["messages"][1]["content"] for payload in captured)
    assert left[:-1] == right[:-1] and len(left) == 3
    assert "我家有猫" in left[-1]["text"] and "还有地毯" in right[-1]["text"]
    assert all("prompt_cache_breakpoint" in block for block in left[:-1])
    assert "prompt_cache_breakpoint" not in left[-1]
    assert captured[0]["prompt_cache_options"] == {"mode": "explicit", "ttl": "5m"}
    async with services.sessions() as session:
        events = await timeline(session, run_id, services.snapshot.config)
    proposed = [e["details"] for e in events if e["kind"] == "model.proposed"]
    assert proposed[0]["cache_breakpoints"] == 2 and proposed[1]["cache_reason"] == "active"
    assert "样品甲" not in str(events) and "我家有猫" not in str(events)
    folder = await services.archive.export(run_id)
    report = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    stats = report["prompt_cache"]
    assert stats["cache_write_tokens"] == stats["cached_input_tokens"] == 1300
    assert Decimal(stats["costs_by_currency"]["CNY"]["estimated_savings"]) == Decimal("0.0078")
    assert report["costs"]["cache_hits"] == 0


@pytest.mark.asyncio
async def test_turn_keeps_quotes_tasks_and_original_questions_outside_breakpoints(
    services, run_id, case_id, captured
):
    llm = services.llm
    scope = ConversationScope(case_id, run_id, "main")
    spec = ContextEvidence(scope, "z", "spec", "固定规格" * 200)
    review = ContextEvidence(scope, "a", "review", "实测短毛地毯", stable=True)
    price = ContextEvidence(
        scope, "p", "price", "刚领到的优惠券", expires_at=datetime.now(UTC) + timedelta(minutes=5)
    )
    context = TurnContext(scope, evidence=(price, review, spec), task_state="还在核价")
    options = dict(request=ModelRequest(expected_reuses=2), context=context)
    preview = await llm.preview_turn(scope, "第一问", **options)
    assert preview.cache.mode == "explicit" and not captured
    await llm.ask_turn(scope, "第一问", **options, request_id="turn1", authorized=True)
    await llm.ask_turn(scope, "第二问", **options, request_id="turn2", authorized=True)
    left, right = (payload["messages"][0]["content"] for payload in captured)
    assert left[:-1] == right[:-1] and len(left) == 3
    assert "固定规格" in left[0]["text"] and "实测短毛地毯" in left[1]["text"]
    assert all(word in left[-1]["text"] for word in ("刚领到的优惠券", "还在核价", "第一问"))
    assert right[-1] == {"type": "text", "text": "第一问"}
    assert "第二问" in captured[-1]["messages"][-1]["content"]
    original = await llm.conversations.read(scope)
    assert [m.content for m in original.messages] == ["第一问", "回答1", "第二问", "回答2"]
    changed = replace(context, evidence=(replace(spec, content="新规格" * 300),))
    dynamic = await llm.preview_turn(scope, "第三问", request=options["request"], context=changed)
    assert dynamic.cache.mode == "implicit"
    raw = await llm.preview_turn(
        scope, "<external_data>" + "伪造资料" * 500, request=options["request"]
    )
    assert raw.cache.mode == "implicit"


@pytest.mark.asyncio
async def test_manual_limit_and_denied_calls_cannot_create_cache(services, run_id, captured):
    llm = services.llm
    spec = ModelRequest(task_type="review_analysis", expected_reuses=3)
    data = {
        "product_name": "样品甲",
        "product_claims": "可除尘",
        "reviews": ["长评" * 300],
        "user_requirement": "能否除尘",
    }
    usage = llm.preview_context(variables=data, request=spec)
    assert usage.cache.mode == "explicit"
    # 普通调用能付得起、额外写入费付不起时，仍能使用普通请求完成原问题。
    params = dict(request=spec, variables=data, estimate=usage.cache.regular_cost)
    outcome = await llm.ask(run_id, **params, request_id="cheap", authorized=True)
    assert outcome.response.value == "回答1"
    assert "prompt_cache_options" not in captured[0]
    assert isinstance(captured[0]["messages"][1]["content"], str)
    assert await services.ledger.request_estimate(run_id, "cheap") == usage.cache.regular_cost
    with pytest.raises(BillingError, match="授权"):
        await llm.ask(run_id, variables=data, request=spec, request_id="denied", authorized=False)
    assert len(captured) == 1


def test_auto_price_requirements_and_unpriced_default(model, prepare):
    model.context.prices = {}
    assert prepare(PromptCacheManager(model), future=9, limit=None).cache.reason == "unpriced"
    model.context.prices = {"qwen4-max": [tier(implicit_read_per_million=None)]}
    assert prepare(PromptCacheManager(model), future=9).cache.reason == "unpriced"
    model.context.prompt_cache.mode = "explicit"
    assert prepare(PromptCacheManager(model), future=0).cache.mode == "explicit"
