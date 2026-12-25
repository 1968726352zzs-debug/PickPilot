"""6.5 隐式缓存。用虚构商品验证 SDK 实际收到的前缀、回执和档案，不以本地相等推测命中。"""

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
from pickpilot.core.credentials import manager
from pickpilot.core.exceptions import ContextError, PromptError
from pickpilot.core.llm import (
    ChatMessage,
    ContextAssembler,
    ContextEvidence,
    ConversationScope,
    History,
    ModelRequest,
    ModelRouter,
    PromptRegistry,
    TokenBudgetManager,
    ToolCall,
    TurnContext,
)
from pickpilot.core.llm.prompts import encode_variable
from pickpilot.core.observability.events import timeline
from pickpilot.core.services import ResearchServices


@pytest.fixture
def scope():
    return ConversationScope(uuid4(), uuid4(), "main")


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
    cfg.context.prices = {}
    return cfg


def assembler(model, **changes):
    route = ModelRouter(model).plan(ModelRequest(**changes))
    return ContextAssembler(TokenBudgetManager(model, route))


def test_template_prefix_stays_identical_without_reordering_review_samples():
    registry = PromptRegistry({"common": "v1", "review_analysis": "v3"})
    data = {
        "product_name": "样品 A",
        "product_claims": "一次吸净",
        "reviews": [{"时间": "上午", "内容": {"猫毛": 3, "灰尘": 1}}, "第二条"],
        "user_requirement": "看猫毛",
    }
    first = registry.render("review_analysis", data)
    rows = [{"内容": {"灰尘": 1, "猫毛": 3}, "时间": "上午"}, "第二条"]
    second = registry.render(
        "review_analysis", {**data, "user_requirement": "看灰尘", "reviews": rows}
    )
    prefix, question = first.user.split("用户需求 ")
    assert "第二条" in prefix and "看猫毛" in question
    assert first.system == second.system and second.user.split("用户需求 ")[0] == prefix
    assert encode_variable("评论", rows) != encode_variable("评论", rows[::-1])
    assert json.loads(encode_variable("评论", rows)) == rows
    bad = {}
    bad["循环"] = bad
    with pytest.raises(PromptError):
        encode_variable("评论", bad)


def test_stable_marker_rejects_temporary_data(scope):
    end = datetime.now(UTC) + timedelta(hours=1)
    for kind, extra in (("price", {}), ("spec", {"expires_at": end})):
        with pytest.raises(ContextError, match="固定"):
            ContextEvidence(scope, "a", kind, "有时效", stable=True, **extra)
    with pytest.raises(ContextError, match="布尔"):
        ContextEvidence(scope, "a", "review", "不明确", stable=1)
    assert not ContextEvidence(scope, "a", "spec", "随时变化", stable=False).fixed
    assert not ContextEvidence(scope, "a", "review", "普通评论").fixed


def test_never_backfill_new_evidence_and_never_revive_removed_sources(model, scope):
    build = assembler(model)
    history = History(
        scope,
        (
            ChatMessage(scope, "user", "第一次只了解 A"),
            ChatMessage(scope, "assistant", "收到"),
            ChatMessage(scope, "user", "增加 B"),
        ),
    )
    spec = ContextEvidence(scope, "b", "spec", "边刷材质", product_id="B")
    ctx = TurnContext(scope, evidence=(spec,), product_ids=("B",))
    first = build.assemble(history, ctx, {})
    follow = history.extend(
        ChatMessage(scope, "assistant", "好的"), ChatMessage(scope, "user", "追问")
    )
    second = build.assemble(follow, ctx, {}, anchor=first.anchor)
    assert first.view.payloads() == second.view.payloads()[:3]
    assert second.view.messages[0].content == "第一次只了解 A"
    assert "边刷材质" in second.view.messages[2].content
    assert second.view.messages[-1].content == "追问"
    for revised in (None, replace(ctx, evidence=()), replace(ctx, product_ids=("A",))):
        result = build.assemble(follow, revised, {}, anchor=first.anchor)
        assert result.anchor is None and "边刷材质" not in str(result.view.payloads())
    changed = replace(ctx, evidence=(replace(spec, content="新的规格"),))
    result = build.assemble(follow, changed, {}, anchor=first.anchor)
    assert "边刷材质" not in str(result.view.payloads())
    assert "新的规格" in result.view.messages[-1].content
    role_change = assembler(model, role="reviewer").assemble(follow, ctx, {}, anchor=first.anchor)
    assert "边刷材质" in role_change.view.messages[-1].content
    # 旧轮不再选中时只能在当前轮携带经本轮授权的原文，不能复活被裁掉的对话。
    trimmed = History(scope, follow.messages[-1:])
    result = build.assemble(trimmed, ctx, {}, anchor=first.anchor)
    assert len(result.view.messages) == 1 and "边刷材质" in result.view.messages[0].content
    assert result.anchor.user_id == follow.messages[-1].message_id


def test_selection_before_sorting_and_tool_order_unchanged(model, scope):
    first = ContextEvidence(scope, "z", "spec", "先选" * 90)
    second = ContextEvidence(scope, "a", "spec", "后选" * 90)
    model.context_tokens = 1100
    question = ChatMessage(scope, "user", "看参数")
    ctx = TurnContext(scope, evidence=(first, second))
    built = assembler(model).assemble(History(scope, (question,)), ctx, {})
    assert built.usage.omitted_evidence == 1 and "先选" in built.view.messages[0].content
    model.context_tokens = 10000
    call = ChatMessage(
        scope, "assistant", "", tool_calls=(ToolCall("a", "price"), ToolCall("b", "spec"))
    )
    tools = (
        call,
        ChatMessage(scope, "tool", "规格", tool_call_id="b", reply_to=call.message_id),
        ChatMessage(scope, "tool", "价格", tool_call_id="a", reply_to=call.message_id),
    )
    history = History(scope, (question, *tools))
    view = assembler(model).assemble(history, ctx, {}).view
    assert view.messages[1:] == history.messages[1:]
    assert view.messages[0].content.index("后选") < view.messages[0].content.index("先选")
    assert history.messages[0].content == "看参数"


@pytest.fixture
def captured(monkeypatch):
    monkeypatch.setattr(manager, "_read_windows", lambda _: "test-only")
    wire = []

    async def intercept(self, request):
        wire.append(json.loads(request.content))
        n = len(wire)
        # 输入量不同，用于检查档案按 Token 加权。第三次缺少缓存字段，保留为未知。
        usage = {"prompt_tokens": n * 2000, "completion_tokens": 1, "total_tokens": n * 2000 + 1}
        if n <= 2:
            usage["prompt_tokens_details"] = {"cached_tokens": 0 if n == 1 else 3000}
        return httpx.Response(
            200,
            json={
                "id": f"test-{n}",
                "object": "chat.completion",
                "created": 1,
                "model": "qwen4-max",
                "usage": usage,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": f"回复{n}"},
                    }
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    return wire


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
    copytree(PROJECT_ROOT / "prompts", tmp_path / "prompts")
    instance = ResearchServices(sessions, ConfigSnapshot(1, cfg), project_root=tmp_path)
    yield instance
    instance.log.close()


@pytest.mark.asyncio
async def test_wire_prefix_and_archive_cover_the_same_calls(services, case_id, run_id, captured):
    llm = services.llm
    scope = ConversationScope(case_id, run_id, "main")
    spec = ContextEvidence(scope, "s", "spec", "产品资料" * 350)
    review = ContextEvidence(scope, "r", "review", "固定样本</external_data>末尾", stable=True)
    price = ContextEvidence(
        scope, "p", "price", "旧券价", expires_at=datetime.now(UTC) + timedelta(minutes=5)
    )
    ctx = TurnContext(scope, evidence=(spec, review, price), task_state="上轮任务")
    changed = replace(
        ctx, task_state="本轮任务", evidence=(replace(price, content="当前券价"), review, spec)
    )
    kwargs = {"estimate": Decimal("0.01"), "authorized": True}
    one = await llm.ask_turn(
        scope, "第一问", context=ctx, system="只引用证据", request_id="q1", **kwargs
    )
    assert one.response.cached_input_tokens == 0
    # 未提交的预览和失败的组装均不能影响下一次成功请求的前缀位置。
    await llm.preview_turn(scope, "换型号", context=replace(ctx, evidence=()))
    with pytest.raises(ContextError):
        await llm.ask_turn(
            scope, "缺资料", context=replace(ctx, protected=(uuid4(),)), request_id="bad", **kwargs
        )
    preview = await llm.preview_turn(scope, "第二问", context=changed)
    two = await llm.ask_turn(scope, "第二问", context=changed, request_id="q2", **kwargs)
    assert two.response.cached_input_tokens == 3000
    first, second = (r["messages"] for r in captured)
    fixed = first[1]["content"].split("<external_data>当前步骤与待办")[0]
    assert "产品资料" in fixed and "固定样本" in fixed and "旧券价" not in fixed
    assert first[0] == second[0] == {"role": "system", "content": "只引用证据"}
    assert second[1]["content"] == fixed + "第一问"
    assert "旧券价" not in str(second) and "上轮任务" not in str(second)
    assert "当前券价" in second[-1]["content"] and "本轮任务" in second[-1]["content"]
    assert "固定样本" not in second[-1]["content"] and "固定样本</external_data>" not in str(second)
    assert second[2]["content"] == "回复1"
    original = await llm.conversations.read(scope)
    assert [m.content for m in original.messages] == [
        "只引用证据",
        "第一问",
        "回复1",
        "第二问",
        "回复2",
    ]
    replay = await llm.ask_turn(scope, "第二问", context=changed, request_id="q2", **kwargs)
    assert replay.receipt_id == two.receipt_id and replay.response is None
    await llm.ask(run_id, "另一次提问", request_id="q3", **kwargs)
    assert len(captured) == 3
    async with services.sessions() as session:
        events = await timeline(session, run_id, services.snapshot.config)
    proposed = [e["details"] for e in events if e["kind"] == "model.proposed"]
    assert proposed[1]["estimated_input_tokens"] == preview.estimated_input_tokens
    assert proposed[1]["prompt_cache_mode"] == proposed[-1]["prompt_cache_mode"] == "implicit"
    assert "prompt_cache_mode" not in proposed[2]
    assert "固定样本" not in str(events) and "当前券价" not in str(events)
    report = await services.archive.show(run_id)
    assert "3000 / 6000" in report and "50.00%" in report and "用量未知 1 次" in report
    folder = await services.archive.export(run_id)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["costs"]["cache_hits"] == 0
    assert manifest["costs"]["pending"] == 3
    assert manifest["prompt_cache"] == dict(
        cached_input_tokens=3000,
        uncached_input_tokens=3000,
        input_tokens=6000,
        known_responses=2,
        unknown_responses=1,
        cache_hit_ratio=0.5,
    )


@pytest.mark.asyncio
async def test_repeated_reviews_keep_questions_at_end_and_do_not_reuse_answers(
    services, run_id, captured
):
    data = {
        "product_name": "示例机型",
        "product_claims": "一遍吸净",
        "reviews": ["一遍之后还有残留" * 170, "第二条"],
    }
    for i, question in enumerate(("短毛地毯", "长毛地毯")):
        outcome = await services.llm.ask(
            run_id,
            request_id=f"r{i}",
            authorized=True,
            estimate=Decimal("0.01"),
            request=ModelRequest(task_type="review_analysis"),
            variables={**data, "user_requirement": question},
        )
        assert outcome.response.value == f"回复{i + 1}"
    one, two = [item["messages"] for item in captured]
    assert one[0] == two[0]
    prefix = one[1]["content"].split("用户需求 ")[0]
    assert "第二条" in prefix and two[1]["content"].startswith(prefix)
    assert "短毛地毯" not in two[1]["content"]
