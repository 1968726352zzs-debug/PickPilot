"""M04 6.3/6.4。价格使用便于手算的虚构单价，所有请求均截断在 HTTP 传输层。"""

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from shutil import copytree
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.config.loader import PROJECT_ROOT
from pickpilot.core.config.schema import PriceTier
from pickpilot.core.credentials import manager
from pickpilot.core.exceptions import BillingError, ContextError
from pickpilot.core.llm import (
    ChatMessage,
    ContextAssembler,
    ContextEvidence,
    ConversationScope,
    History,
    ImageInput,
    ModelRequest,
    ModelRouter,
    TokenBudgetManager,
    ToolCall,
    TurnContext,
)
from pickpilot.core.observability.events import timeline
from pickpilot.core.services import ResearchServices


@pytest.fixture
def settings(config_snapshot):
    cfg = config_snapshot.config
    cfg.model.text = "qwen-plus"
    cfg.model.vision = "qwen4-max"
    cfg.model.role_overrides = {}
    cfg.model.routing.unavailable_models = []
    cfg.model.routing.tasks.general = "off"
    cfg.model.base_url = "https://llm-example.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    cfg.model.max_tokens = 16
    cfg.model.context_tokens = 4096
    cfg.model.context.target_ratio = 0.6
    cfg.model.context.pressure_ratio = 0.8
    cfg.model.context.recent_tokens = None
    cfg.model.context.prices = {
        "qwen-plus": [PriceTier(up_to=5000, input_per_million=1, output_per_million=2)]
    }
    cfg.credential_refs.bailian = "test-only"
    cfg.budget.currency = "CNY"
    cfg.budget.pricing_version = "offline"
    cfg.budget.max_cost_per_call = cfg.budget.max_cost_per_run = 0.004
    return cfg


@pytest.fixture
def scope():
    return ConversationScope(uuid4(), uuid4(), "main")


def budget(cfg, **kwargs):
    route = ModelRouter(cfg.model).plan(ModelRequest())
    return TokenBudgetManager(cfg.model, route, **kwargs)


def test_whole_request_changes_price_at_tier_boundary(settings):
    # 前 100 个输入及 16 个输出共 132 微元。101 个输入起，整个请求一起进入下一档。
    tiers = settings.model.context.prices["qwen-plus"]
    tiers[0].up_to = 100
    tiers.append(PriceTier(up_to=200, input_per_million=2, output_per_million=4))
    for amount, expected in [
        ("0", 0),
        ("0.000031", 0),
        ("0.000131", 99),
        ("0.000132", 100),
        ("0.000265", 100),
        ("0.000266", 101),
        ("1", 200),
    ]:
        b = budget(settings, available=Decimal(amount))
        assert b.limit == expected and b.capacity == 4096
        assert b.quote(100) == Decimal("0.000132")
        assert b.quote(101) == Decimal("0.000266")
        assert b.quote(201) is None
    settings.model.context_tokens = 50
    assert budget(settings, available=Decimal("1")).limit == 50


def test_price_must_match_final_model(settings):
    settings.model.text = "qwen4-max"
    with pytest.raises(BillingError, match="价目"):
        budget(settings, available=Decimal("1"))


@pytest.mark.parametrize(
    ("count", "pressure"),
    [
        (59, "normal"),
        (60, "near"),
        (79, "near"),
        (80, "compress"),
        (100, "compress"),
        (101, "exceeded"),
    ],
)
def test_pressure_uses_reduced_limit(settings, count, pressure):
    b = budget(settings, available=Decimal("0.000132"))
    assert b.pressure(count) == pressure


def test_local_counter_is_per_model_and_failure_is_conservative(settings):
    assert budget(settings, tokenizers={"qwen-plus": len}).count("毛发") == 2
    other = budget(settings, tokenizers={"qwen4-max": len})
    assert other.count("毛发") == 6 and other.counter == "utf8"
    for broken in (
        Mock(side_effect=ValueError("私密")),
        Mock(return_value=True),
        Mock(return_value=0),
    ):
        b = budget(settings, tokenizers={"qwen-plus": broken})
        assert b.count("毛发") == 6 and b.counter == "fallback"


def tool_turn(scope):
    call = ChatMessage(
        scope, "assistant", "", tool_calls=(ToolCall("a", "review"), ToolCall("b", "spec"))
    )
    return (
        ChatMessage(scope, "user", "查一下"),
        call,
        ChatMessage(scope, "tool", "参数", reply_to=call.message_id, tool_call_id="b"),
        ChatMessage(scope, "tool", "评论", reply_to=call.message_id, tool_call_id="a"),
    )


def test_preserve_whole_tool_group_or_skip_it(settings, scope):
    prior = (*tool_turn(scope), ChatMessage(scope, "assistant", "已查到"))
    question = ChatMessage(scope, "user", "能吸猫毛吗")
    history = History(scope, (*prior, question))
    ctx = TurnContext(scope)
    settings.model.context_tokens = 170
    assembler = ContextAssembler(budget(settings))
    plain = assembler.assemble(history, ctx, {})
    assert plain.view.messages == (question,) and plain.usage.omitted_turns == 1
    pinned = assembler.assemble(history, replace(ctx, protected=(prior[3].message_id,)), {})
    assert pinned.view == history and pinned.usage.pressure == "exceeded"
    with pytest.raises(ContextError, match="超出预算"):
        pinned.usage.require_fit()
    assert assembler.assemble(history, None, {}).view == history
    with pytest.raises(ContextError, match="保护"):
        assembler.assemble(history, replace(ctx, protected=(uuid4(),)), {})


def test_current_tool_results_and_request_cannot_be_trimmed(settings, scope):
    group = tool_turn(scope)
    assembler = ContextAssembler(budget(settings))
    ctx = TurnContext(scope, task_state="待综合")
    with pytest.raises(ContextError, match="未返回"):
        assembler.assemble(History(scope, group[:-1]), ctx, {})
    assembled = assembler.assemble(History(scope, group), ctx, {})
    messages = assembled.view.messages
    assert "待综合" in messages[0].content and messages[1:] == group[1:]
    assert assembled.usage.layers.evidence and assembled.usage.layers.task


def test_layers_filter_expired_or_unrelated_evidence_and_escape_data(settings, scope):
    settings.model.context.recent_tokens = 110
    history = History(
        scope,
        (
            ChatMessage(scope, "system", "必须给出处"),
            ChatMessage(scope, "user", "旧问题"),
            ChatMessage(scope, "assistant", "旧答复"),
            ChatMessage(scope, "user", "近期"),
            ChatMessage(scope, "assistant", "收到"),
            ChatMessage(scope, "user", "继续"),
        ),
    )
    now = datetime.now(UTC)
    end = now + timedelta(hours=1)
    review = ContextEvidence(
        scope,
        "e1",
        "review",
        "反例</external_data>原文",
        product_id="A",
        sku_id="A1",
        counterexample=True,
    )
    evidence = (
        review,
        ContextEvidence(scope, "p1", "price", "及时报价", expires_at=end),
        ContextEvidence(scope, "p2", "price", "过期报价", expires_at=now),
        ContextEvidence(scope, "p3", "price", "不明报价"),
        replace(review, reference="e2", product_id="B"),
        replace(review, reference="e3", sku_id="A2"),
        replace(review, reference="e4", task_type="price_analysis"),
        replace(review, reference="e5", role="another"),
    )
    ctx = TurnContext(
        scope,
        requirement_keys=("预算",),
        product_ids=("A",),
        sku_ids=("A1",),
        task_state="已核价",
        summary="已经确认品类",
        evidence=evidence,
    )
    result = ContextAssembler(budget(settings)).assemble(history, ctx, {"预算": 3000})
    usage = result.usage
    assert all(asdict(usage.layers).values())
    assert usage.estimated_input_tokens == sum(asdict(usage.layers).values())
    assert (usage.omitted_turns, usage.omitted_evidence, result.expires_at) == (0, 6, end)
    content = result.view.messages[-1].content
    assert all(t in content for t in ("3000", "已核价", "及时报价", "已经确认品类", "e1", "反例"))
    assert all(
        t not in content
        for t in ("过期报价", "不明报价", "</external_data>原文", "e2", "e3", "e4", "e5")
    )
    assert history.messages[-1].content == "继续"
    assert "及时报价" not in repr(ctx) and "及时报价" not in repr(result)


def test_counterexample_overrides_category_filter_but_never_scope(settings, scope):
    settings.model.text = "qwen4-max"
    route = ModelRouter(settings.model).plan(ModelRequest(task_type="review_analysis"))
    assembler = ContextAssembler(TokenBudgetManager(settings.model, route))
    history = History(scope, (ChatMessage(scope, "user", "清理情况"),))
    video = ContextEvidence(scope, "v", "video", "仍有残留")
    ctx = TurnContext(scope, evidence=(video,))
    assert assembler.assemble(history, ctx, {}).usage.omitted_evidence == 1
    key = replace(video, counterexample=True)
    result = assembler.assemble(history, replace(ctx, evidence=(key,)), {})
    assert "仍有残留" in result.view.messages[-1].content
    with pytest.raises(ContextError, match="其他对话"):
        replace(ctx, evidence=(replace(key, scope=replace(scope, agent_id="other")),))
    with pytest.raises(ContextError, match="重复"):
        replace(ctx, evidence=(video, video))
    with pytest.raises(ContextError, match="过期"):
        assembler.assemble(
            history, replace(ctx, evidence=(replace(key, expires_at=datetime.now(UTC)),)), {}
        )
    with pytest.raises(ContextError, match="不匹配"):
        assembler.assemble(
            history, replace(ctx, evidence=(replace(video, required=True, role="other"),)), {}
        )


def test_required_evidence_never_silently_disappears(settings, scope):
    history = History(scope, (ChatMessage(scope, "user", "对比"),))
    note = ContextEvidence(scope, "large", "review", "长" * 2000)
    assembler = ContextAssembler(budget(settings))
    ctx = TurnContext(scope, evidence=(note,))
    assert assembler.assemble(history, ctx, {}).usage.omitted_evidence == 1
    important = replace(ctx, evidence=(replace(note, counterexample=True),))
    with pytest.raises(ContextError, match="超出预算"):
        assembler.assemble(history, important, {}).usage.require_fit()


@pytest.fixture
def offline(monkeypatch):
    read = Mock(return_value="only-a-test")
    captured = []
    monkeypatch.setattr(manager, "_read_windows", read)

    async def intercept(self, request):
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": f"fake-{len(captured)}",
                "object": "chat.completion",
                "created": 1,
                "model": "qwen-plus",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "已完成"},
                    }
                ],
                "usage": {"prompt_tokens": 13, "completion_tokens": 2, "total_tokens": 15},
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    return read, captured


@pytest.fixture
def services(settings, sessions, tmp_path, offline):
    instance = ResearchServices(sessions, ConfigSnapshot(1, settings), project_root=tmp_path)
    yield instance
    instance.log.close()


@pytest.mark.asyncio
async def test_live_preview_matches_wire_and_no_body_is_persisted(
    services, case_id, run_id, offline
):
    scope = ConversationScope(case_id, run_id, "main")
    llm = services.llm
    before = await llm.conversations.append(
        scope, ChatMessage(scope, "user", "旧问题" * 1000), ChatMessage(scope, "assistant", "收到")
    )
    ctx = TurnContext(
        scope,
        requirement_keys=("需求",),
        task_state="核实清洁效果",
        evidence=(ContextEvidence(scope, "r1", "review", "地毯上仍有短毛", counterexample=True),),
    )
    usage = await llm.preview_turn(scope, "再看看", context=ctx)
    assert usage.input_budget == 3968 and usage.omitted_turns == 1
    assert await llm.conversations.read(scope) == before
    assert not await services.ledger.has_request(run_id, "first")
    offline[0].assert_not_called()
    outcome = await llm.ask_turn(scope, "再看看", context=ctx, request_id="first", authorized=True)
    wire = offline[1][0]["messages"]
    assert len(wire) == 1
    assert all(
        t in wire[0]["content"]
        for t in ("比较地面清洁效果", "核实清洁效果", "地毯上仍有短毛", "再看看")
    )
    assert usage.estimated_input_tokens == len(
        json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()
    )
    assert usage.estimated_cost == await services.ledger.request_estimate(run_id, "first")
    after = await llm.conversations.read(scope)
    assert after.messages[:-2] == before.messages
    assert [m.content for m in after.messages[-2:]] == ["再看看", "已完成"]
    next_usage = await llm.preview_turn(scope, "继续")
    assert next_usage.available_cost == Decimal("0.004") - usage.estimated_cost
    async with services.sessions() as session:
        events = await timeline(session, run_id, services.snapshot.config)
    info = next(e["details"] for e in events if e["kind"] == "model.proposed")
    reply = next(e["details"] for e in events if e["kind"] == "model.response")
    assert info["layer_tokens"] == asdict(usage.layers)
    assert (info["omitted_turns"], info["context_pressure"], info["token_counter"]) == (
        1,
        usage.pressure,
        "utf8",
    )
    assert reply["input_token_delta"] == 13 - usage.estimated_input_tokens
    assert "地毯上仍有短毛" not in str(events) and "核实清洁效果" not in str(events)
    replay = await llm.ask_turn(scope, "再看看", context=ctx, request_id="first", authorized=True)
    assert replay.receipt_id == outcome.receipt_id and len(offline[1]) == 1


@pytest.mark.asyncio
async def test_dynamic_limit_blocks_send_and_reuses_original_receipt(
    services, case_id, run_id, offline
):
    llm = services.llm
    first = await llm.ask(run_id, "a" * 3968, request_id="full", authorized=True)
    assert await services.ledger.request_estimate(run_id, "full") == Decimal("0.004")
    scope = ConversationScope(case_id, run_id, "main")
    usage = await llm.preview_turn(scope, "继续")
    assert usage.input_budget == 0 and usage.pressure == "exceeded"
    with pytest.raises(BillingError):
        await llm.ask_turn(scope, "继续", request_id="empty", authorized=True)
    again = await llm.ask(run_id, "a" * 3968, request_id="full", authorized=True)
    assert first.receipt_id == again.receipt_id and len(offline[1]) == 1
    offline[0].assert_called_once()
    assert not await services.ledger.has_request(run_id, "empty")


@pytest.mark.asyncio
async def test_missing_requirements_wrong_scope_or_low_estimate_stop_before_key(
    services, case_id, run_id, offline
):
    llm = services.llm
    scope = ConversationScope(case_id, run_id, "main")
    for ctx in (
        TurnContext(scope, requirement_keys=("未知字段",)),
        TurnContext(replace(scope, agent_id="other")),
    ):
        with pytest.raises(ContextError):
            await llm.ask_turn(scope, "比较", request_id="wrong", context=ctx, authorized=True)
    with pytest.raises(BillingError):
        await llm.ask_turn(
            scope, "比较", request_id="low", estimate=Decimal("0.000001"), authorized=True
        )
    with pytest.raises(BillingError):
        await llm.ask(run_id, "比较", request_id="denied", authorized=False)
    offline[0].assert_not_called()
    assert offline[1] == [] and not (await llm.conversations.read(scope)).messages


@pytest.mark.asyncio
async def test_optional_image_only_affects_route_when_explicitly_pinned(
    settings, services, case_id, run_id
):
    settings.model.context.prices = {}
    settings.model.context_tokens = 50000
    scope = ConversationScope(case_id, run_id, "main")
    llm = services.llm
    photo = ChatMessage(
        scope, "user", "旧截图", images=(ImageInput(b"\xff\xd8\xffsample", "image/jpeg"),)
    )
    await llm.conversations.append(scope, photo, ChatMessage(scope, "assistant", "已读"))
    ctx = TurnContext(scope)
    no_image = await llm.preview_turn(scope, "对比", context=ctx)
    assert no_image.image_tokens == 0 and no_image.omitted_turns == 1
    included = await llm.preview_turn(
        scope, "对比", context=replace(ctx, protected=(photo.message_id,))
    )
    assert included.image_tokens == settings.model.context.image_tokens
    assert included.omitted_turns == 0 and included.layers.recent >= included.image_tokens


def test_keep_recent_contiguous_and_before_optional_evidence(settings, scope):
    settings.model.context_tokens = 500
    history = History(
        scope,
        (
            ChatMessage(scope, "user", "预算 5000"),
            ChatMessage(scope, "assistant", "好的"),
            ChatMessage(scope, "user", "改到 3000"),
            ChatMessage(scope, "assistant", "详情" * 150),
            ChatMessage(scope, "user", "继续"),
        ),
    )
    assembler = ContextAssembler(budget(settings))
    result = assembler.assemble(history, TurnContext(scope), {})
    assert result.view.messages == history.messages[-1:] and result.usage.omitted_turns == 2
    short = History(
        scope,
        (
            *history.messages[:3],
            ChatMessage(scope, "assistant", "好"),
            history.messages[-1],
        ),
    )
    # 单独能放下评论，加上最近一轮后超过 400 的压力线。此时优先保留最新条件。
    note = ContextEvidence(scope, "r", "review", "评" * 75)
    ctx = TurnContext(scope, evidence=(note,))
    single = History(scope, short.messages[-1:])
    assert assembler.assemble(single, ctx, {}).usage.omitted_evidence == 0
    result = assembler.assemble(short, ctx, {})
    assert "改到 3000" in [msg.content for msg in result.view.messages]
    assert result.usage.omitted_evidence == 1


@pytest.mark.asyncio
async def test_replay_of_completed_turn_never_rechecks_expired_price_or_sends(
    services, case_id, run_id, offline
):
    llm = services.llm
    scope = ConversationScope(case_id, run_id, "main")
    price = ContextEvidence(
        scope,
        "p",
        "price",
        "券后价",
        required=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    before = TurnContext(scope, evidence=(price,))
    expired = TurnContext(scope, evidence=(replace(price, expires_at=datetime.now(UTC)),))
    first = await llm.ask_turn(scope, "查价", context=before, request_id="p1", authorized=True)
    with pytest.raises(BillingError, match="授权"):
        await llm.ask_turn(scope, "查价", context=expired, request_id="p1", authorized=False)
    with pytest.raises(BillingError, match="估价"):
        await llm.ask_turn(
            scope, "查价", context=expired, request_id="p1", authorized=True, estimate=Decimal("1")
        )
    again = await llm.ask_turn(scope, "查价", context=expired, request_id="p1", authorized=True)
    assert again.receipt_id == first.receipt_id and again.response is None
    with pytest.raises(ContextError, match="过期"):
        await llm.ask_turn(scope, "查价", context=expired, request_id="p2", authorized=True)
    assert len(offline[1]) == 1
    async with services.sessions() as session:
        events = await timeline(session, run_id, services.snapshot.config)
    replay = [e["details"] for e in events if e["kind"] == "model.proposed"][-1]
    assert replay["context_stage"] == "replay" and "estimated_input_tokens" not in replay


@pytest.mark.asyncio
@pytest.mark.parametrize("automatic", [False, True])
async def test_insufficient_minimum_batch_budget_spends_nothing(
    settings, sessions, tmp_path, run_id, offline, automatic
):
    copytree(PROJECT_ROOT / "prompts", tmp_path / "prompts")
    settings.model.context_tokens = 3100
    settings.model.routing.tasks.review_analysis = "off"
    settings.agent.prompt_versions = {"common": "v1", "review_analysis": "v1", "context": "v1"}
    settings.budget.max_cost_per_run = 0.008
    if not automatic:
        settings.model.context.prices = {}
    service = ResearchServices(sessions, ConfigSnapshot(1, settings), project_root=tmp_path)
    try:
        args = dict(
            request=ModelRequest(task_type="review_analysis"),
            variables={
                "product_name": "虚构机器",
                "user_requirement": "检查短毛地毯边缘",
                "product_claims": "一遍吸净",
                "reviews": ["A" * 1100, "B" * 1100],
            },
            field="reviews",
        )
        assert service.llm.plan_batches(**args).minimum_calls == 3
        for amount, reason in [(None, "明确"), (Decimal("0.004"), "最少批次")]:
            with pytest.raises(BillingError, match=reason):
                await service.llm.ask_batched(
                    run_id,
                    **args,
                    request_id="batch",
                    authorized=True,
                    max_calls=3,
                    estimate_per_call=amount,
                )
        assert not await service.ledger.has_request(run_id, "batch")
        offline[0].assert_not_called()
        assert not offline[1]
    finally:
        service.log.close()
