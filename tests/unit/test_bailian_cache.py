"""用内存回执和截断网络的真实 SDK，核实百炼输入缓存统计的来源与边界。"""

import json

import httpx
import pytest
from langchain_core.messages import AIMessage
from pydantic import SecretStr

from pickpilot.core.exceptions import ModelError
from pickpilot.core.llm.bailian import _parse, generate
from pickpilot.core.llm.contracts import ModelRoute


@pytest.mark.parametrize(
    ("tokens", "details", "expected"),
    [
        (0, {"cached_tokens": 0}, 0),
        (8, {"cached_tokens": 8}, 8),
        (8, {"cached_tokens": 9}, None),
        (8, {"cached_tokens": -1}, None),
        (8, {"cached_tokens": False}, None),
        (8, {"cached_tokens": "3"}, None),
        (8, {"cached_tokens": 1.5}, None),
        (8, {"cached_tokens": None}, None),
        (8, {"cache_write_tokens": 3}, None),
        (8, ["unexpected"], None),
        (None, {"cached_tokens": 0}, None),
        (True, {"cached_tokens": 1}, None),
    ],
)
def test_parse_only_counts_reported_cache_within_input(
    tokens: object, details: object, expected: int | None
) -> None:
    # 即使框架提供了另一个缓存计数，回执缺项或非法也不能回退到该数值。
    answer = AIMessage(
        content="已完成",
        response_metadata={
            "finish_reason": "stop",
            "token_usage": {"prompt_tokens": tokens, "prompt_tokens_details": details},
        },
        usage_metadata={
            "input_tokens": 8,
            "output_tokens": 1,
            "total_tokens": 9,
            "input_token_details": {"cache_read": 4},
        },
    )
    result = _parse(answer)
    assert result.cached_input_tokens == expected
    assert result.value == "已完成"
    assert result.amount is None


@pytest.mark.parametrize(
    ("total", "details", "expected"),
    [
        (8, {"cache_write_tokens": 8}, (None, 8)),
        (8, {"cache_creation_input_tokens": 0}, (None, 0)),
        (8, {"cache_write_tokens": 3, "cache_creation_input_tokens": 3}, (None, 3)),
        (8, {"cached_tokens": 4, "cache_write_tokens": 4}, (4, 4)),
        (8, {"cached_tokens": 4, "cache_write_tokens": 5}, (None, None)),
        (
            8,
            {"cached_tokens": 2, "cache_write_tokens": 1, "cache_creation_input_tokens": 3},
            (2, None),
        ),
        (8, {"cache_write_tokens": 1, "cache_creation_input_tokens": True}, (None, None)),
        (8, {"cache_write_tokens": -1}, (None, None)),
        (8, {"cache_write_tokens": 9}, (None, None)),
        (8, {"cache_write_tokens": "3"}, (None, None)),
        (None, {"cached_tokens": 0, "cache_write_tokens": 0}, (None, None)),
    ],
)
def test_cache_write_alias_and_read_write_consistency(total, details, expected):
    # 明细异常时仍交付正常回答与原始总输入量，不猜测写入量或改写账单。
    answer = AIMessage(
        content="已完成",
        response_metadata={
            "finish_reason": "stop",
            "token_usage": {"prompt_tokens": total, "prompt_tokens_details": details},
        },
    )
    result = _parse(answer)
    assert (result.cached_input_tokens, result.cache_write_tokens) == expected
    assert result.value == "已完成" and result.input_tokens == total and result.amount is None


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch):
    # 在 HTTP 层截断，覆盖 LangChain 与 OpenAI SDK 的完整消息和回执转换。
    requests = []
    usages = []

    async def intercept(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        index = len(requests)
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": f"offline-{index}",
                "object": "chat.completion",
                "created": 1,
                "model": "qwen4-max",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "已完成"},
                    }
                ],
                "usage": {
                    **usages[index],
                    "completion_tokens": 1,
                    "total_tokens": usages[index]["prompt_tokens"] + 1,
                },
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercept)
    route = ModelRoute(
        task_type="general",
        role=None,
        input_type="text",
        image_count=0,
        preferred_model="qwen4-max",
        model="qwen4-max",
        effort="off",
        max_tokens=16,
        timeout_seconds=30,
        temperature=None,
        reason="离线单测",
    )
    return route, requests, usages


@pytest.mark.asyncio
async def test_bailian_sdk_distinguishes_missing_zero_and_hit(offline) -> None:
    # 三次复用相同输入。每次都应取得自己的供应商回执，不能复用上次回答。
    route, requests, usages = offline
    usages.extend(
        [
            {"prompt_tokens": 8},
            {"prompt_tokens": 8, "prompt_tokens_details": {"cached_tokens": 0}},
            {"prompt_tokens": 8, "prompt_tokens_details": {"cached_tokens": 5}},
        ]
    )
    messages = [{"role": "user", "content": "比较两款商品"}]
    for index, expected in enumerate((None, 0, 5)):
        result = await generate(
            "https://example.invalid/compatible-mode/v1", route, SecretStr("offline"), messages
        )
        assert result.provider_request_id == f"offline-{index}"
        assert (result.input_tokens, result.output_tokens) == (8, 1)
        assert result.cached_input_tokens == expected
        assert result.cache_write_tokens is None
    assert len(requests) == 3
    for body in requests:
        assert body["messages"] == [{"role": "user", "content": "比较两款商品"}]
        assert not any("cache" in key for key in body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ttl", "details", "expected"),
    [
        (
            "5m",
            {"cached_tokens": 0, "cache_write_tokens": 2048, "cache_creation_input_tokens": 2048},
            (0, 2048),
        ),
        ("1h", {"cached_tokens": 1024, "cache_creation_input_tokens": 1024}, (1024, 1024)),
        ("5m", {"cached_tokens": 2048, "cache_write_tokens": 0}, (2048, 0)),
    ],
)
async def test_sdk_preserves_manual_breakpoints_and_ttl(offline, ttl, details, expected):
    route, requests, usages = offline
    usages.append({"prompt_tokens": 2304, "prompt_tokens_details": details})
    # 问题和手动断点分块，防止 SDK 转换时吞掉断点或把末尾问题也标为可缓存。
    messages = [
        {"role": "system", "content": "按证据回答"},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "规格清单" * 400,
                    "prompt_cache_breakpoint": {"mode": "explicit"},
                },
                {
                    "type": "text",
                    "text": "使用说明" * 400,
                    "prompt_cache_breakpoint": {"mode": "explicit"},
                },
                {"type": "text", "text": "能用在地毯上吗？"},
            ],
        },
    ]
    result = await generate(
        "https://example.invalid/compatible-mode/v1",
        route,
        SecretStr("offline"),
        messages,
        cache_ttl=ttl,
    )
    assert len(requests) == 1
    body = requests[0]
    assert body["messages"] == messages
    assert body["prompt_cache_options"] == {"mode": "explicit", "ttl": ttl}
    assert body["enable_thinking"] is False and body["max_completion_tokens"] == 16
    assert (result.cached_input_tokens, result.cache_write_tokens) == expected
    assert result.input_tokens == 2304 and result.amount is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ttl", "marker"),
    [
        (None, {"prompt_cache_breakpoint": {"mode": "explicit"}}),
        ("1h", {}),
        ("30m", {"prompt_cache_breakpoint": {"mode": "explicit"}}),
        ("5m", {"prompt_cache_breakpoint": {"mode": "implicit"}}),
        (None, {"extras": {"prompt_cache_breakpoint": {"mode": "explicit"}}}),
        (None, {"cache_control": {"type": "ephemeral"}}),
    ],
)
async def test_inconsistent_cache_request_never_sends(offline, ttl, marker):
    # 断点与 TTL 不一致时不能按另一种收费方式兜底发送。
    route, requests, _ = offline
    messages = [{"role": "user", "content": [{"type": "text", "text": "私密资料", **marker}]}]
    with pytest.raises(ModelError, match="缓存") as error:
        await generate(
            "https://example.invalid/compatible-mode/v1",
            route,
            SecretStr("offline"),
            messages,
            cache_ttl=ttl,
        )
    assert not requests and "私密资料" not in str(error.value)
