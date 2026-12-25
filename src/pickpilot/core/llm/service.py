"""M04 统一入口。先在本地确定能力和预算参数，再交给 M03 网关控制实际发送。"""

import asyncio
from collections.abc import Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.config.loader import PROJECT_ROOT
from pickpilot.core.credentials import CredentialManager
from pickpilot.core.exceptions import BillingError, ContextError, CredentialError, PromptError
from pickpilot.core.observability.gateway import Call, CallGateway, CallResult, Outcome
from pickpilot.core.observability.tracing import in_worker_task

from .assembly import Assembly, ContextAssembler, TurnContext, history_images
from .batching import BatchPlan, BatchPlanner, Part
from .cache_policy import with_costs
from .context import ContextUsage, TokenBudgetManager, Tokenizers, measure_context
from .contracts import ModelRequest, ModelRoute
from .conversations import ConversationStore
from .history import ChatMessage, ConversationScope, History
from .messages import build_messages
from .prefix import PrefixAnchor
from .prompt_cache import PromptCacheManager
from .prompts import PromptRegistry, RenderedPrompt
from .router import ModelRouter


class ModelService:
    """所有专家共用同一入口。仅预览路由时，无需提供密钥、运行编号或预算。"""

    def __init__(
        self,
        snapshot: ConfigSnapshot,
        calls: CallGateway,
        *,
        project_root: Path = PROJECT_ROOT,
        tokenizers: Tokenizers | None = None,
    ) -> None:
        self._snapshot = snapshot
        self._calls = calls
        self._tokenizers = dict(tokenizers or {})
        self.prompt_cache = PromptCacheManager(snapshot.config.model, self._tokenizers)
        self.conversations = ConversationStore(calls.sessions)
        self.prompts = PromptRegistry(
            snapshot.config.agent.prompt_versions, project_root=project_root
        )

    def plan(self, request: ModelRequest) -> ModelRoute:
        """只预览路由。发送时会用同一版本重新决策，调用方不能传入自制路由绕开规则。"""
        return ModelRouter(self._snapshot.config.model).plan(request)

    def _check_call(self, estimate: Decimal | None) -> None:
        # 付费 Worker 需要持久化结果引用后才能安全核账，沿用直接调用阶段的保护。
        if in_worker_task():
            raise BillingError("后台模型任务需要先接入结果保存和核账流程")
        if estimate is None and not self._snapshot.config.model.context.prices:
            raise BillingError("未配置核实价目，请提供正数 Decimal 预估费用")
        if estimate is not None and (
            not isinstance(estimate, Decimal) or not estimate.is_finite() or estimate <= 0
        ):
            raise BillingError("模型调用需要正数 Decimal 预估费用")

        self._snapshot.require(
            "model.base_url",
            "credential_refs.bailian",
            "budget.currency",
            "budget.pricing_version",
        )

    def _offline_limit(self) -> Decimal | None:
        """静态预览不查账，只取配置上限。未启用价表时沿用调用方提供的正数估价。"""
        config = self._snapshot.config
        if not config.model.context.prices:
            return None
        policy = config.budget
        if not policy.currency or not policy.pricing_version:
            raise BillingError("自动估价须先核实并填写币种和价目版本")
        if policy.max_cost_per_call is None or policy.max_cost_per_run is None:
            raise BillingError("自动估价需要单次和整轮费用上限")
        return Decimal(str(min(policy.max_cost_per_call, policy.max_cost_per_run)))

    async def _funds(
        self, run_id: UUID, request_id: str | None, estimate: Decimal | None
    ) -> tuple[Decimal | None, Decimal | None]:
        """动态预览只读账本，不能替代网关发送前的原子预留。已有回执按原估价重放。"""
        if not self._snapshot.config.model.context.prices:
            return None, estimate
        policy = self._snapshot.config.budget
        if not policy.currency or not policy.pricing_version:
            raise BillingError("自动估价须先核实并填写币种和价目版本")
        if estimate is not None and (
            not isinstance(estimate, Decimal) or not estimate.is_finite() or estimate <= 0
        ):
            raise BillingError("预估费用须为正数 Decimal")
        if request_id is not None:
            previous = await self._calls.ledger.request_estimate(run_id, request_id)
            if previous is not None:
                if previous <= 0 or (estimate is not None and estimate != previous):
                    raise BillingError("该请求已有其他估价，请核对原始回执")
                return previous, previous
        available = await self._calls.ledger.available_budget(
            run_id, currency=policy.currency, pricing_version=policy.pricing_version
        )
        # 手动估价沿用既有预留语义。不能为了容纳更多资料自动调高调用方传入的金额。
        if estimate is not None and estimate > available:
            raise BillingError("预估费用超过单次或整轮剩余上限")
        return available if estimate is None else estimate, estimate

    @staticmethod
    def _reservation(usage: ContextUsage, estimate: Decimal | None) -> Decimal:
        amount = estimate if estimate is not None else usage.estimated_cost
        if amount is None or amount <= 0:
            raise BillingError("没有可用的预估费用，已停止发送")
        return amount

    def preview_context(
        self,
        prompt: str | None = None,
        *,
        variables: Mapping[str, object] | None = None,
        system: str | None = None,
        request: ModelRequest | None = None,
    ) -> ContextUsage:
        """离线计算实际消息长度。剩余空间为负时，调用方可以先调整资料，无须提供密钥。"""
        spec = request if request is not None else ModelRequest()
        route = self.plan(spec)
        prompt, system, rendered = self._render(route, prompt, system, variables)
        usage = measure_context(
            self._snapshot.config.model,
            route,
            prompt,
            system,
            available=self._offline_limit(),
            tokenizers=self._tokenizers,
        )

        return self.prompt_cache.plan(usage, route, spec, system, prompt, rendered)

    def _render(
        self,
        route: ModelRoute,
        prompt: str | None,
        system: str | None,
        variables: Mapping[str, object] | None,
    ) -> tuple[str, str | None, RenderedPrompt | None]:
        # 预览和真实发送共用模板选择，不能让用户资料直接替代系统指令。
        if variables is not None:
            if prompt is not None or system is not None:
                raise PromptError("使用模板变量时请勿另传 prompt 或 system")
            rendered = self.prompts.render(route.task_type, variables, role=route.role)
            return rendered.user, rendered.system, rendered
        if prompt is None:
            raise PromptError("请提供提示词文本或模板变量")
        return prompt, system, None

    def _batches(
        self,
        request: ModelRequest,
        variables: Mapping[str, object],
        field: str,
        optional_indices: tuple[int, ...],
        available: Decimal | None = None,
    ) -> tuple[BatchPlanner, BatchPlan]:
        router = ModelRouter(self._snapshot.config.model)
        planner = BatchPlanner(
            router.config, router.plan(request), self.prompts, variables, field, available=available
        )
        return planner, planner.plan(optional_indices)

    def plan_batches(
        self,
        request: ModelRequest,
        variables: Mapping[str, object],
        *,
        field: str,
        optional_indices: tuple[int, ...] = (),
    ) -> BatchPlan:
        """预览批次、裁剪下标和最低调用次数，既不访问账本也不发出请求。"""
        return self._batches(request, variables, field, optional_indices, self._offline_limit())[1]

    async def ask_batched(
        self,
        run_id: UUID,
        *,
        request: ModelRequest,
        variables: Mapping[str, object],
        field: str,
        request_id: str,
        authorized: bool,
        max_calls: int,
        estimate_per_call: Decimal,
        optional_indices: tuple[int, ...] = (),
    ) -> Outcome:
        """只有显式授权的分批任务才能多次发送。限次和单次估价均包含摘要与合并。"""
        if estimate_per_call is None:
            raise BillingError("分批调用必须明确每次预留的金额")
        self._check_call(estimate_per_call)
        if type(max_calls) is not int or max_calls < 1:
            raise ContextError("分批调用需要明确的正整数次数上限")
        # 不接受外部自行构造的计划。按本轮快照重新核对，避免伪造预算或跳过必需资料。
        available, _ = await self._funds(run_id, request_id, estimate_per_call)
        planner, plan = await asyncio.to_thread(
            self._batches, request, variables, field, optional_indices, available
        )
        limit = min(max_calls, planner.model.context.max_calls)
        if 1 < plan.minimum_calls <= limit and not await self._calls.ledger.has_request(
            run_id, request_id
        ):
            # 首批执行前检查整轮能否负担已知的最低次数。回放交由原回执处理。
            policy = self._snapshot.config.budget
            assert policy.currency is not None and policy.pricing_version is not None
            with localcontext() as ctx:
                ctx.prec = len(estimate_per_call.as_tuple().digits) + len(str(plan.minimum_calls))
                minimum = estimate_per_call * plan.minimum_calls
            await self._calls.ledger.available_budget(
                run_id,
                currency=policy.currency,
                pricing_version=policy.pricing_version,
                minimum_total=minimum,
            )

        async def send(part: Part, ordinal: int) -> Outcome:
            # 第一批沿用原号，重复启动时 M03 可直接拦截。后续按调用顺序稳定派生，
            # 各自预留、授权和核账，程序崩溃后不能换一个新号再次付费。
            child = request_id
            if ordinal > 1:
                root = sha256(request_id.encode()).hexdigest()
                child = f"context:{root}:{ordinal}"
            return await self._invoke(
                run_id,
                request,
                planner.route,
                part.prompt.user,
                part.prompt.system,
                part.prompt,
                request_id=child,
                authorized=authorized,
                estimate=estimate_per_call,
                part=part,
            )

        return await planner.execute(plan, limit, send)

    async def ask(
        self,
        run_id: UUID,
        prompt: str | None = None,
        *,
        variables: Mapping[str, object] | None = None,
        request_id: str,
        authorized: bool,
        estimate: Decimal | None = None,
        system: str | None = None,
        request: ModelRequest | None = None,
    ) -> Outcome:
        """传 variables 时按路由选模板。直接传文本时沿用原来的单轮调用方式。"""
        self._check_call(estimate)
        spec = request if request is not None else ModelRequest()
        route = self.plan(spec)
        text, system, rendered = await asyncio.to_thread(
            self._render, route, prompt, system, variables
        )
        return await self._invoke(
            run_id,
            spec,
            route,
            text,
            system,
            rendered,
            request_id=request_id,
            authorized=authorized,
            estimate=estimate,
        )

    def _prepare_turn(
        self,
        history: History,
        prompt: str | None,
        system: str | None,
        variables: Mapping[str, object] | None,
        request: ModelRequest | None,
        context: TurnContext | None,
        requirements: Mapping[str, object],
        available: Decimal | None,
        anchor: PrefixAnchor | None,
    ) -> tuple[History, ModelRoute, RenderedPrompt | None, Assembly]:
        """预览和正式请求都从同一份只读快照构造消息，不在此处修改会话。"""
        spec = request if request is not None else ModelRequest()
        if not isinstance(spec, ModelRequest) or not isinstance(spec.images, tuple):
            raise ContextError("模型请求或图片序列格式不正确")
        # 先确定必发图片，再按真实附件选择模型。没有显式分层范围时沿用全量历史。
        previous = history_images(history, context, continuing=prompt is None and variables is None)
        route = self.plan(replace(spec, images=previous + spec.images))
        rendered = None
        if prompt is not None or variables is not None:
            text, system, rendered = self._render(route, prompt, system, variables)
            if system is not None:
                if not history.messages:
                    history = history.extend(ChatMessage(history.scope, "system", system))
                elif history.messages[0].role != "system" or history.messages[0].content != system:
                    raise ContextError("同一对话的系统指令不能中途替换，请使用独立的 Agent 实例")
            history = history.extend(ChatMessage(history.scope, "user", text, images=spec.images))
        elif system is not None or spec.images:
            raise ContextError("追加图片或系统指令时请一并提供本轮问题")

        budget = TokenBudgetManager(
            self._snapshot.config.model, route, available=available, tokenizers=self._tokenizers
        )
        assembled = ContextAssembler(budget).assemble(history, context, requirements, anchor=anchor)
        return history, route, rendered, self.prompt_cache.turn(assembled, spec, budget, rendered)

    async def _requirements(
        self, scope: ConversationScope, context: TurnContext | None
    ) -> dict[str, object]:
        if context is None:
            return {}
        if not isinstance(context, TurnContext) or context.scope != scope:
            raise ContextError("本轮上下文不属于当前选购、版本和 Agent")
        if not context.requirement_keys:
            return {}
        return await self.conversations.requirements(scope, context.requirement_keys)

    async def preview_turn(
        self,
        scope: ConversationScope,
        prompt: str | None = None,
        *,
        variables: Mapping[str, object] | None = None,
        system: str | None = None,
        request: ModelRequest | None = None,
        context: TurnContext | None = None,
        estimate: Decimal | None = None,
    ) -> ContextUsage:
        """读取已提交的同范围历史，不读取模型密钥、不计费，也不保存预览问题。"""
        snapshot = await self.conversations._snapshot(scope)
        requirements = await self._requirements(scope, context)
        available, _ = await self._funds(scope.run_id, None, estimate)
        _, _, _, assembled = await asyncio.to_thread(
            self._prepare_turn,
            snapshot.history,
            prompt,
            system,
            variables,
            request,
            context,
            requirements,
            available,
            snapshot.anchor,
        )
        return assembled.usage

    async def _replay_turn(
        self, scope: ConversationScope, request_id: str, authorized: bool, estimate: Decimal | None
    ) -> Outcome:
        """已提交的同号请求只取回执。报价过期、预算变化都不应触发重新组装或发送。"""
        previous = await self._calls.ledger.request_estimate(scope.run_id, request_id)
        if previous is None or previous <= 0:
            raise BillingError("多轮历史已有回复但找不到有效回执，请核账，未重新发送")
        if estimate is not None and previous != estimate:
            raise BillingError("该请求已有其他估价，请核对原始回执")
        config = self._snapshot.config
        assert config.budget.currency is not None
        # 保留网关的授权、供应商、币种、价目版本和去重校验。不为重放伪造原始路由用量。
        call = Call(
            kind="model",
            name="conversation",
            provider=config.sources.analysis.provider,
            request_id=request_id,
            estimate=previous,
            currency=config.budget.currency,
            pricing_version=config.budget.pricing_version,
            routing={"context_stage": "replay"},
        )

        async def refuse_send() -> CallResult:
            raise BillingError("无法复用已有回执，未重新发送")

        return await self._calls.invoke(scope.run_id, call, refuse_send, authorized=authorized)

    async def ask_turn(
        self,
        scope: ConversationScope,
        prompt: str | None = None,
        *,
        request_id: str,
        authorized: bool,
        estimate: Decimal | None = None,
        variables: Mapping[str, object] | None = None,
        system: str | None = None,
        request: ModelRequest | None = None,
        context: TurnContext | None = None,
    ) -> Outcome:
        """显式选择多轮调用。只从范围取 run_id，避免消息在一个版本、费用记到另一个版本。"""
        self._check_call(estimate)
        async with self.conversations._edit(scope, request_id=request_id) as edit:
            if edit.replay:
                if context is not None and (
                    not isinstance(context, TurnContext) or context.scope != scope
                ):
                    raise ContextError("本轮上下文不属于当前选购、版本和 Agent")
                return await self._replay_turn(scope, request_id, authorized, estimate)
            requirements = await self._requirements(scope, context)
            available, estimate = await self._funds(scope.run_id, request_id, estimate)
            history, route, rendered, assembled = await asyncio.to_thread(
                self._prepare_turn,
                edit.history,
                prompt,
                system,
                variables,
                request,
                context,
                requirements,
                available,
                edit.anchor,
            )
            usage = assembled.usage
            usage.require_fit()
            # 只投影给 SDK。成功后仍然在下方的完整 history 上追加回答。
            messages = await asyncio.to_thread(assembled.view.payloads)
            outcome = await self._dispatch(
                scope.run_id,
                route,
                rendered,
                usage,
                messages,
                request_id=request_id,
                authorized=authorized,
                estimate=estimate,
                stage="conversation",
                expires_at=assembled.expires_at,
            )
            # pending 是费用尚未核对，不代表模型失败。只收到重复请求回执、半截回复或
            # 过滤结果时，保留原快照，不能把未答的问题或不完整结论带到下一轮。
            reply = outcome.response
            if reply is not None and reply.status == "succeeded":
                if not isinstance(reply.value, str) or not reply.value.strip():
                    raise ContextError("未取得完整回复，已保留原对话")
                edit.history = history.extend(ChatMessage(scope, "assistant", reply.value))
                # 只有完整答复和原始问题一起提交时才记位置。拒绝、取消、重放都不动快照。
                edit.anchor = assembled.anchor
            return outcome

    async def _invoke(
        self,
        run_id: UUID,
        spec: ModelRequest,
        route: ModelRoute,
        prompt: str,
        system: str | None,
        rendered: RenderedPrompt | None,
        *,
        request_id: str,
        authorized: bool,
        estimate: Decimal | None,
        part: Part | None = None,
    ) -> Outcome:
        config = self._snapshot.config
        limits = config.model.routing
        # 即使分批计划事先算过，每次发送前仍按最终消息复核。普通调用绝不静默裁剪或追加付费。
        available, estimate = await self._funds(run_id, request_id, estimate)
        usage = await asyncio.to_thread(
            measure_context,
            config.model,
            route,
            prompt,
            system,
            available=available,
            tokenizers=self._tokenizers if part is None else None,
        )
        usage.require_fit()
        # 分批的原始片段和中间摘要会随批次变化，不把整批的复用预期套给每一片。
        if part is None:
            usage = await asyncio.to_thread(
                self.prompt_cache.plan, usage, route, spec, system, prompt, rendered, run_id=run_id
            )

        # 在读取密钥和预留费用前拒绝格式不符或超限的输入。图片编码交给线程池，
        # 不让较大的截图阻塞事件循环。数据只提供给 SDK，网关只接收消息数量。
        prepare = partial(
            build_messages,
            prompt,
            system,
            spec.images,
            max_images=limits.max_images,
            max_image_bytes=limits.max_image_bytes,
            max_total_bytes=limits.max_total_bytes,
        )
        messages = await asyncio.to_thread(prepare) if spec.images else prepare()
        return await self._dispatch(
            run_id,
            route,
            rendered,
            usage,
            messages,
            request_id=request_id,
            authorized=authorized,
            estimate=estimate,
            stage=part.stage if part else "single",
            part=part,
        )

    async def _dispatch(
        self,
        run_id: UUID,
        route: ModelRoute,
        rendered: RenderedPrompt | None,
        usage: ContextUsage,
        messages: list[dict[str, Any]],
        *,
        request_id: str,
        authorized: bool,
        estimate: Decimal | None,
        stage: str,
        part: Part | None = None,
        expires_at: datetime | None = None,
    ) -> Outcome:
        """三种入口共用 M03 网关，保留原有的权限、费用、重放和脱敏约束。"""
        config = self._snapshot.config
        assert config.model.base_url is not None and config.budget.currency is not None
        base_url = config.model.base_url
        fresh = authorized is True and not await self._calls.ledger.has_request(run_id, request_id)
        candidate = (
            usage.cache if fresh else usage.cache.implicit("replay" if authorized else "disabled")
        )
        async with self.prompt_cache.coordinate(candidate) as plan:
            if usage.cache.ttl and not plan.ttl:
                # 等待创建超时或没有确认时恢复普通估价。手动设置的预留金额仍保持原值。
                usage = replace(usage, estimated_cost=plan.regular_cost)
            wire = plan.messages(messages)
            call = Call(
                kind="model",
                name=route.model,
                provider=config.sources.analysis.provider,
                request_id=request_id,
                estimate=self._reservation(usage, estimate),
                currency=config.budget.currency,
                pricing_version=config.budget.pricing_version,
                template_version=rendered.version if rendered else None,
                common_template_version=rendered.common_version if rendered else None,
                template_digest=rendered.digest if rendered else None,
                routing={
                    "task_kind": route.task_type,
                    "role": route.role,
                    "input_type": route.input_type,
                    "image_count": route.image_count,
                    "preferred_model": route.preferred_model,
                    "model": route.model,
                    "effort": route.effort,
                    "max_tokens": route.max_tokens,
                    "timeout_seconds": route.timeout_seconds,
                    "temperature": route.temperature,
                    "used_fallback": route.used_fallback,
                    "reason": route.reason,
                    "config_version": self._snapshot.version,
                    "estimated_input_tokens": usage.estimated_input_tokens,
                    "input_budget": usage.input_budget,
                    "image_token_reserve": usage.image_tokens,
                    "context_stage": stage,
                    # 请求策略与实际回执分开，选择显式缓存也不等于本次命中。
                    **plan.routing(),
                    "context_pressure": usage.pressure,
                    "token_counter": usage.counter,
                    "context_capacity": usage.capacity,
                    "layer_tokens": asdict(usage.layers),
                    "omitted_turns": usage.omitted_turns,
                    "omitted_evidence": usage.omitted_evidence,
                    **(
                        {
                            "context_version": part.prompt.context_version,
                            "batch_index": part.index,
                            "batch_count": part.count,
                            "batch_level": part.level,
                            "item_count": part.items,
                            "omitted_count": part.omitted,
                        }
                        if part
                        else {}
                    ),
                },
            )

            if expires_at is not None and expires_at <= datetime.now(UTC):
                raise ContextError("选入的证据已经过期，请复核后重新组装")

            # 明确授权后再取凭据。凭据缺失时还没有向账本预留费用，修好配置即可继续。
            # 拒绝的请求仍交给网关记录，网关不会执行下面的 send。
            key = None
            if fresh:
                credentials = CredentialManager(config.credential_refs.model_dump())
                key = await asyncio.to_thread(credentials.get, "bailian")
                if not all("!" <= char <= "~" for char in key.get_secret_value()):
                    raise CredentialError("百炼凭据格式无效，请检查是否含空格或换行")

            async def send() -> CallResult:
                if key is None:
                    raise BillingError("本次调用未准备凭据，请核对授权和已有回执")
                if expires_at is not None and expires_at <= datetime.now(UTC):
                    raise ContextError("证据在等待期间过期，请核对本次预留并更新资料")
                # 延迟加载 SDK，管理配置、查看历史、复用回执都无需初始化模型。
                from .bailian import generate

                if plan.ttl:
                    reply = await generate(base_url, route, key, wire, cache_ttl=plan.ttl)
                else:
                    reply = await generate(base_url, route, key, wire)
                return with_costs(reply, config.model.context.prices.get(route.model, []), plan)

            # M03 在发送前核对实时预算和重复请求。只记录消息数，正文默认不采集。
            outcome = await self._calls.invoke(
                run_id,
                call,
                send,
                authorized=authorized,
                request={"messages": [m["role"] for m in messages]},
            )
            if outcome.response is not None:
                self.prompt_cache.observe(plan, outcome.response)
            return outcome
