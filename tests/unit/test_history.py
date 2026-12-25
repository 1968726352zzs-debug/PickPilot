"""M04 6.1/6.2 消息、工具关系与跨调研隔离。仅使用临时 SQLite。"""

import asyncio
from dataclasses import FrozenInstanceError
from uuid import UUID, uuid4

import pytest

from pickpilot.core.exceptions import ContextError
from pickpilot.core.llm import ChatMessage, ConversationScope, ConversationStore, History, ToolCall
from pickpilot.core.models import RunStatus
from pickpilot.core.repositories import CaseRepository, RunRepository


def scope_for(agent="main"):
    return ConversationScope(uuid4(), uuid4(), agent)


@pytest.mark.parametrize("agent", ["", " main", "bad name", "bad\x00", None])
def test_scope_requires_unambiguous_ids(agent):
    with pytest.raises(ContextError):
        scope_for(agent)
    with pytest.raises(ContextError):
        ConversationScope(UUID(int=0), uuid4(), "main")


def test_invalid_messages_do_not_leak_body_or_corrupt_source():
    scope = scope_for()
    for role, extra in (
        ("developer", {}),
        ("user", {"tool_calls": (ToolCall("a", "price"),)}),
        ("tool", {"tool_call_id": "a"}),
        ("assistant", {"reply_to": uuid4()}),
        ("assistant", {"tool_calls": (ToolCall("a", "x"), ToolCall("a", "y"))}),
        ("system", {"images": []}),
    ):
        with pytest.raises(ContextError) as caught:
            ChatMessage(scope, role, "用户私密文本", **extra)
        assert "用户私密文本" not in str(caught.value)

    for arguments in ('["私密"]', '{"金额":NaN}', "私密文本", {"参数": []}):
        with pytest.raises(ContextError) as caught:
            ToolCall("a", "price", arguments)
        assert "私密" not in str(caught.value)


def test_message_order_identity_and_snapshot_immutability():
    scope = scope_for()
    question = ChatMessage(scope, "user", "示例用户原话")
    answer = ChatMessage(scope, "assistant", "示例答复")
    first = History(scope).extend(question)
    both = first.extend(answer)
    assert first.messages == (question,)
    assert both.messages[0].message_id == question.message_id != answer.message_id
    assert (question.source, answer.source) == ("user", "main")
    assert "示例用户原话" not in repr(first)
    with pytest.raises(FrozenInstanceError):
        question.content = "修改原记录"
    with pytest.raises(ContextError, match="编号重复"):
        both.extend(question)
    with pytest.raises(ContextError):
        both.extend(ChatMessage(scope, "system", "试图替换指令"))
    with pytest.raises(ContextError):
        History(scope).extend(answer)
    with pytest.raises(ContextError):
        first.extend(ChatMessage(scope, "user", "未答复时插入"))
    with pytest.raises(ContextError):
        both.extend(ChatMessage(scope_for(), "user", "其他选购"))


def result(parent, call_id):
    return ChatMessage(
        parent.scope, "tool", "工具结果", tool_call_id=call_id, reply_to=parent.message_id
    )


def test_tool_id_reuse_cannot_accept_late_result_from_another_step():
    scope = scope_for("review_a")
    call = ToolCall("same", "search", '{"query":"样本原文"}')
    first = ChatMessage(scope, "assistant", "", tool_calls=(call,))
    second = ChatMessage(scope, "assistant", "", tool_calls=(call,))
    history = History(scope).extend(
        ChatMessage(scope, "user", "查评价"), first, result(first, "same"), second
    )
    with pytest.raises(ContextError):
        history.extend(result(first, "same"))
    with pytest.raises(ContextError):
        history.extend(ChatMessage(scope, "assistant", "提前总结"))
    with pytest.raises(ContextError):
        history.require_ready()
    complete = history.extend(result(second, "same"))
    complete.require_ready()
    assert "样本原文" not in repr(complete)
    # SDK 可以调整外发字典，不能借此修改之后的对话。
    wire = complete.payloads()
    wire[1]["tool_calls"][0]["function"]["name"] = "changed"
    assert complete.payloads()[1]["tool_calls"][0]["function"]["name"] == "search"


@pytest.mark.asyncio
async def test_parallel_results_and_all_or_nothing_append(sessions, case_id, run_id):
    scope = ConversationScope(case_id, run_id, "main")
    store = ConversationStore(sessions)
    parent = ChatMessage(
        scope, "assistant", "", tool_calls=(ToolCall("a", "price"), ToolCall("b", "reviews"))
    )
    initial = await store.append(scope, ChatMessage(scope, "user", "查两项"), parent)
    assert initial.pending == {"a", "b"}
    with pytest.raises(ContextError):
        await store.append(scope, result(parent, "a"), result(parent, "a"))
    assert await store.read(scope) == initial

    await asyncio.gather(*(store.append(scope, result(parent, key)) for key in ("b", "a")))
    final = await store.read(scope)
    assert not final.pending
    assert {m.tool_call_id for m in final.messages[2:]} == {"a", "b"}
    with pytest.raises(ContextError):
        await store.append(scope, result(parent, "a"))


@pytest.mark.asyncio
async def test_switch_case_revision_and_agent_then_resume(
    sessions, case_id, run_id, config_snapshot
):
    async with sessions.begin() as session:
        runs = RunRepository(session)
        revision = await runs.create(
            case_id, inputs={"预算": 3000}, config=config_snapshot, parent_run_id=run_id
        )
        other = await CaseRepository(session).create("笔记本电脑")
        laptop = await runs.create(other.id, inputs={}, config=config_snapshot)
    store = ConversationStore(sessions)
    scopes = [
        ConversationScope(case_id, run_id, "review_a"),
        ConversationScope(case_id, run_id, "review_b"),
        ConversationScope(case_id, revision.id, "review_a"),
        ConversationScope(other.id, laptop.id, "review_a"),
    ]
    for key in scopes:
        assert not (await store.read(key)).messages
        await store.append(key, ChatMessage(key, "user", "同一句话"))
    snapshots = [await store.read(key) for key in reversed(scopes)]
    assert len({h.messages[0].message_id for h in snapshots}) == len(scopes)
    with pytest.raises(ContextError):
        await store.read(ConversationScope(other.id, run_id, "review_a"))
    with pytest.raises(ContextError):
        await store.append(scopes[0], ChatMessage(scopes[1], "assistant", "串入另一实例"))

    await store.clear(scopes[2])
    assert not (await store.read(scopes[2])).messages
    assert await store.read(scopes[0]) == snapshots[-1]

    async with sessions.begin() as session:
        await RunRepository(session).transition(case_id, run_id, status=RunStatus.PAUSED)
    assert await store.read(scopes[0]) == snapshots[-1]
    with pytest.raises(ContextError, match="只能查看"):
        await store.append(scopes[0], ChatMessage(scopes[0], "assistant", "暂停后追加"))
