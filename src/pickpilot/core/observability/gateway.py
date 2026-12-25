"""模型和工具共用的调用边界。发送动作由后续适配器注入，回放、拒绝和缓存命中不执行它。"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from time import monotonic
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.config import ProjectConfig
from pickpilot.core.exceptions import BillingError, TraceError
from pickpilot.core.tasks.contracts import TaskLease

from .events import ROUTE_FIELDS, append_event, prompt_cache_usage
from .ledger import CostLedger
from .privacy import redact_model_role
from .runtime import RuntimeLog
from .tracing import current, span


@dataclass(frozen=True, kw_only=True)
class Call:
    """request_id 标识同一逻辑请求，跨恢复保持不变。call_id 标识这一次发起动作。"""

    kind: Literal["model", "tool"]
    name: str
    provider: str
    request_id: str
    currency: str
    estimate: Decimal
    pricing_version: str | None = None
    call_id: UUID = field(default_factory=uuid4)
    parent_call_id: UUID | None = None
    # 任务名由模型路由的 task_kind 给出，摘要只计算模板文本，不能混入用户变量。
    template_version: str | None = None
    common_template_version: str | None = None
    template_digest: str | None = None
    tools: tuple[str, ...] = ()
    evidence_ids: tuple[UUID, ...] = ()
    cached_result: UUID | None = None
    # 仅允许记录本地决策摘要。原始图片、提示词和供应商明细不得混入这些字段。
    routing: Mapping[str, object] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, kw_only=True)
class CallResult:
    """实际返回值留在内存，持久化的结果用编号引用。费用或用量未知时保留空值。"""

    value: object = None
    result_ref: UUID | None = None
    amount: Decimal | None = None
    provider_request_id: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_tokens: int | None = None
    # 仅供展示的缓存费用估算，实付仍只使用供应商回执中的 amount。
    cache_costs: Mapping[str, Decimal] | None = field(default=None, repr=False)
    output_tokens: int | None = None
    first_token_ms: int | None = None
    status: Literal["succeeded", "empty", "filtered", "truncated", "interrupted"] = "succeeded"
    summary: str | None = None
    reason_code: str | None = None
    evidence_ids: tuple[UUID, ...] = ()

    def __post_init__(self) -> None:
        # 用量异常只影响统计，不能触发重试或改变实际核账。
        read, write = prompt_cache_usage(
            self.input_tokens, self.cached_input_tokens, self.cache_write_tokens
        )
        object.__setattr__(self, "cached_input_tokens", read)
        object.__setattr__(self, "cache_write_tokens", write)


@dataclass(frozen=True)
class Outcome:
    receipt_id: UUID
    state: str
    result_ref: UUID | None
    # 重复请求只交还已保存的引用，调用方可以据此读取已有结果。
    response: CallResult | None


class CallGateway:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        config: ProjectConfig | Callable[[], ProjectConfig],
        ledger: CostLedger,
        log: RuntimeLog,
    ) -> None:
        self.sessions = sessions
        self.config = config
        self.ledger = ledger
        self.log = log

    async def invoke(
        self,
        run_id: UUID,
        call: Call,
        send: Callable[[], Awaitable[CallResult]],
        *,
        authorized: bool,
        request: Mapping[str, Any] | None = None,
        body_allowed: bool = False,
        lease: TaskLease | None = None,
    ) -> Outcome:
        """调用方逐次提供权限结论和来源许可。模型选择工具本身不会授予执行或采集权限。"""
        caller = current(run_id)
        if call.kind not in ("model", "tool") or not isinstance(call.call_id, UUID):
            raise TraceError("调用类型或编号无效")
        if lease and (lease.run_id != run_id or (caller and caller.attempt_id != lease.attempt_id)):
            raise TraceError("调用与任务租约不匹配")
        if caller and caller.task_id and call.estimate and not lease:
            raise BillingError("后台付费调用必须携带当前任务租约")
        parent = call.parent_call_id or (caller.call_id if caller else None)
        started = monotonic()
        common: dict[str, Any] = {
            "name": call.name,
            "provider": call.provider,
            "currency": call.currency,
            "price_version": call.pricing_version,
        }

        async def record(
            action: str, status: str, *, body: Mapping[str, Any] | None = None, **details: object
        ) -> None:
            if action == "response" and call.kind == "model":
                # 旧提议事件可能先于响应清理。保留响应所属模式，便于单独判断写量是否缺失。
                details["prompt_cache_mode"] = call.routing.get("prompt_cache_mode")
            if action == "proposed" and call.kind == "model":
                # 只在提议事件附带一次，避免重复扩大每条请求和响应日志。
                details.update({k: v for k, v in call.routing.items() if k in ROUTE_FIELDS})
                # 本地角色可能恰好叫 analysis。先单独遮盖此标识，避免整条版本和路由
                # 记录被当成模型内部消息，也不放宽实际消息正文的脱敏规则。
                role = details.get("role")
                if isinstance(role, str):
                    details["role"] = redact_model_role(role)
                if call.template_version is not None:
                    details["common_template_version"] = call.common_template_version
                    details["template_digest"] = call.template_digest
            async with self.sessions.begin() as session:
                await append_event(
                    session,
                    run_id,
                    call.kind + "." + action,
                    status,
                    call_id=call.call_id,
                    parent_call_id=parent,
                    details={**common, **details},
                    body=body,
                    body_allowed=body_allowed,
                    config=self.config() if callable(self.config) else self.config,
                )

        with span(
            run_id,
            call.kind + ".invoke",
            call_id=call.call_id,
            task_id=lease.task_id if lease else None,
            attempt_id=lease.attempt_id if lease else None,
        ) as ctx:
            # 拒绝的动作也有记录，只保留公开的意图和来源。正文只在获准实际发送时采集。
            await record(
                "proposed",
                "proposed",
                evidence_ids=call.evidence_ids,
                template_version=call.template_version,
                tools=call.tools,
            )
            try:
                reservation = await self.ledger.reserve(
                    run_id,
                    request_id=call.request_id,
                    provider=call.provider,
                    kind=call.kind,
                    authorized=authorized,
                    estimate=call.estimate,
                    currency=call.currency,
                    pricing_version=call.pricing_version,
                    cache_hit=call.cached_result is not None,
                    result_ref=call.cached_result,
                    lease=lease,
                )
            except BillingError as exc:
                await record("denied", "denied", reason=str(exc))
                raise
            common["receipt_id"] = reservation.receipt_id
            if not reservation.dispatch:
                await record(
                    "reuse",
                    reservation.state,
                    cache_hit=reservation.state == "cached",
                    result_id=reservation.result_ref,
                )
                return Outcome(
                    reservation.receipt_id, reservation.state, reservation.result_ref, None
                )

            # 发送前的记录失败时绝不越过此处。事务结束后才等待外部 IO，避免长期占用连接。
            messages = (request or {}).get("messages")
            await record(
                "request",
                "dispatching",
                body=request,
                message_count=len(messages) if isinstance(messages, list) else None,
                evidence_ids=call.evidence_ids,
            )
            try:
                result = await send()
                receipt = await self.ledger.confirm(
                    run_id,
                    reservation.receipt_id,
                    provider_request_id=result.provider_request_id,
                    amount=result.amount,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    result_ref=result.result_ref,
                )
            except (Exception, asyncio.CancelledError) as exc:
                # 请求可能已经扣费，超时或取消只标记中断。账本保持待核对，不推测实际金额。
                await asyncio.to_thread(
                    self.log.emit,
                    "ERROR",
                    call.kind + ".invoke",
                    module="gateway",
                    run_id=run_id,
                    call_id=call.call_id,
                    task_id=ctx.task_id,
                    attempt_id=ctx.attempt_id,
                    trace_id=ctx.trace_id,
                    span_id=ctx.span_id,
                    error=exc,
                    next_action="reconcile",
                )
                await record(
                    "response",
                    "interrupted",
                    error_code=type(exc).__name__,
                    elapsed_ms=int((monotonic() - started) * 1000),
                )
                raise
            # 正数表示供应商报告的输入比估算多。没有真实用量时保持缺失，不能用 0 推算。
            estimated = call.routing.get("estimated_input_tokens")
            delta = (
                result.input_tokens - estimated
                if call.kind == "model"
                and type(estimated) is int
                and type(result.input_tokens) is int
                else None
            )
            key = "response" if call.kind == "model" else "result"
            await record(
                "response",
                result.status,
                body={key: result.value} if result.value is not None else None,
                amount=receipt.amount,
                result_id=receipt.result_ref,
                input_tokens=result.input_tokens,
                input_token_delta=delta,
                # 供应商缓存仅描述输入用量，与整次结果复用的 cache_hit 分开记录。
                **(
                    {
                        "cached_input_tokens": result.cached_input_tokens,
                        "cache_write_tokens": result.cache_write_tokens,
                        "cache_costs": result.cache_costs,
                    }
                    if call.kind == "model"
                    else {}
                ),
                output_tokens=result.output_tokens,
                evidence_ids=result.evidence_ids,
                reason_code=result.reason_code,
                summary=result.summary,
                first_token_ms=result.first_token_ms,
                elapsed_ms=int((monotonic() - started) * 1000),
            )
            if receipt.state == "pending" and lease and lease.paid:
                # 即使接口有返回，未核实费用的付费任务仍须进入 M02 的待核账状态。
                raise BillingError("已收取调用结果，费用待核对")
            return Outcome(receipt.id, receipt.state, receipt.result_ref, result)
