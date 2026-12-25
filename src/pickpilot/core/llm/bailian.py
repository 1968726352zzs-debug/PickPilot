"""将百炼的 OpenAI 兼容接口适配为 PickPilot 的一次异步图文调用。"""

import asyncio
from typing import Any, Literal

import httpx
import openai
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from langsmith import tracing_context
from pydantic import SecretStr

from pickpilot.core.exceptions import ModelError
from pickpilot.core.observability.gateway import CallResult

from .contracts import ModelRoute
from .registry import capabilities


def _tokens(value: object) -> int | None:
    # 只记录供应商实际报告的非负整数。缺失值不能用 SDK 的默认 0 代替。
    return value if type(value) is int and 0 <= value < 2**63 else None


def _parse(answer: AIMessage) -> CallResult:
    """只提取公开回答和必要的回执字段，丢弃原始附加数据及推理字段。"""
    metadata = answer.response_metadata
    usage = metadata.get("token_usage")
    if not isinstance(usage, dict):
        usage = {}
    # answer.id 可能由 LangChain 在本地生成，不能拿它当作供应商的扣费凭证。
    receipt = metadata.get("id")
    if not isinstance(receipt, str) or not receipt.strip() or "\x00" in receipt:
        receipt = None
    reason = metadata.get("finish_reason")
    status: Literal["filtered", "truncated", "succeeded", "empty"]
    if reason == "content_filter" or answer.additional_kwargs.get("refusal"):
        status, reason, text = "filtered", "content_filter", ""
    elif (
        reason not in ("stop", "length")
        or answer.tool_calls
        or answer.invalid_tool_calls
        or not isinstance(answer.content, str)
    ):
        # 当前只支持单轮文本输出。不能把未知结束原因或工具指令当成完整的购物建议。
        raise ModelError("百炼未返回可识别的文本结果，请核对本次回执")
    else:
        text = answer.content
        status = "truncated" if reason == "length" else "succeeded" if text.strip() else "empty"

    # 仅读取百炼原始回执。LangChain 的 usage_metadata 会给缺失的输入量补 0，
    # 不能据此判断是否命中。缓存量包含在输入总量中，明确返回的 0 也应原样保留。
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        details = {}
    # 写入量的两个字段是别名，SDK 还可能把缺少的标准字段补成 None。
    # 同值只取一次，矛盾时写入量未知。读写总和由 CallResult 统一核对。
    writes = {
        _tokens(details[name])
        for name in ("cache_write_tokens", "cache_creation_input_tokens")
        if details.get(name) is not None
    }

    # 用量和实付金额分开处理。没有账单金额时让 M03 保留预估值，等待核账。
    return CallResult(
        value=text,
        status=status,
        reason_code=reason,
        provider_request_id=receipt.strip() if receipt else None,
        input_tokens=_tokens(usage.get("prompt_tokens")),
        cached_input_tokens=_tokens(details.get("cached_tokens")),
        cache_write_tokens=writes.pop() if len(writes) == 1 else None,
        output_tokens=_tokens(usage.get("completion_tokens")),
    )


def _has_breakpoint(messages: list[dict[str, Any]]) -> bool:
    # 仅有断点也可能触发写缓存收费。核对上层已审批的标记与有效期，不能静默降级，
    # 也不能让旧标记或 SDK 自动提取的 extras 额外创建未经预估的断点。
    marked = False
    for message in messages:
        blocks = message.get("content")
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            extras = block.get("extras")
            if "cache_control" in block or (
                isinstance(extras, dict) and "prompt_cache_breakpoint" in extras
            ):
                raise ModelError("缓存断点须直接标注在用户文本块上")
            if "prompt_cache_breakpoint" not in block:
                continue
            if (
                message.get("role") != "user"
                or block.get("type") != "text"
                or block["prompt_cache_breakpoint"] != {"mode": "explicit"}
            ):
                raise ModelError("显式缓存断点格式无效")
            marked = True
    return marked


async def generate(
    base_url: str,
    route: ModelRoute,
    key: SecretStr,
    messages: list[dict[str, Any]],
    *,
    cache_ttl: Literal["5m", "1h"] | None = None,
) -> CallResult:
    """仅供网关在授权及预算检查后调用。所有失败都交回网关，SDK 不自动重试。"""
    endpoint = base_url + "/chat/completions"
    # 仅传一个输出限制字段。思考任务的上限同时包含推理和回答，关闭时不发送推理强度。
    options: dict[str, object] = {
        "enable_thinking": route.effort != "off",
        capabilities(route.model).output_field: route.max_tokens,
    }
    if route.effort != "off":
        options["reasoning_effort"] = route.effort
    if _has_breakpoint(messages) != (cache_ttl is not None):
        raise ModelError("显式缓存断点与有效期须同时提供")
    if cache_ttl is not None:
        # 仅使用上层已核准的手动断点。implicit 选项会额外缓存末尾的用户问题，
        # 所以普通请求必须省略整个选项，不能用该枚举表示默认隐式缓存。
        if cache_ttl not in ("5m", "1h"):
            raise ModelError("显式缓存有效期无效")
        options["prompt_cache_options"] = {"mode": "explicit", "ttl": cache_ttl}

    async def check_target(request: httpx.Request) -> None:
        # 即使本机还配置了其他 SDK 网关，也只能把凭据发往本轮选定的百炼地址。
        if request.method != "POST" or str(request.url) != endpoint:
            raise ModelError("模型请求地址与百炼配置不一致")
        # 不向百炼转发其他项目的组织、项目标识或追踪请求头。
        # 保留 SDK 解析原始响应所需的标识，否则 LangChain 无法读取回执。
        allowed = {
            "host",
            "authorization",
            "content-type",
            "content-length",
            "accept",
            "x-stainless-raw-response",
        }
        for name in list(request.headers):
            if name not in allowed:
                del request.headers[name]

    try:
        # HTTP 的读超时只约束单次等待，外层 timeout 同时限制整次异步调用。
        # 关闭外部追踪、LangChain 本地回答缓存和自动跳转。供应商的前缀复用由回执反映。
        with tracing_context(enabled=False), httpx.Client(trust_env=False) as sync_client:
            async with (
                asyncio.timeout(route.timeout_seconds),
                httpx.AsyncClient(
                    trust_env=False, follow_redirects=False, event_hooks={"request": [check_target]}
                ) as client,
            ):
                chat = ChatOpenAI(
                    model=route.model,
                    api_key=key,
                    base_url=base_url,
                    http_client=sync_client,
                    http_async_client=client,
                    openai_proxy=None,
                    timeout=route.timeout_seconds,
                    max_retries=0,
                    temperature=route.temperature,
                    use_responses_api=False,
                    cache=False,
                    disable_streaming=True,
                    # 走 extra_body 保留供应商字段原名，避免 SDK 自动转换旧版参数。
                    extra_body=options,
                )
                return _parse(await chat.ainvoke(messages))
    except ModelError:
        raise
    except (TimeoutError, openai.APITimeoutError):
        message = "百炼请求超时，请先核对调用回执，避免重复扣费"
    except (openai.AuthenticationError, openai.PermissionDeniedError):
        message = "百炼拒绝访问，请核对凭据、业务空间和模型权限"
    except openai.RateLimitError:
        message = "百炼限制了本次调用，请核对额度与调用频率"
    except openai.APIConnectionError:
        message = "无法连接百炼，请检查网络和业务空间地址"
    except openai.APIStatusError as exc:
        message = f"百炼请求失败（HTTP {exc.status_code}），请核对模型和参数"
    except Exception:
        # SDK 的响应解析错误可能包含整个请求或回包。仅转换这一处第三方异常，
        # 在 except 外抛出，防止异常链带出原文。协程取消仍会正常向上传递。
        message = "百炼响应异常，请核对模型配置与返回格式"
    raise ModelError(message)
