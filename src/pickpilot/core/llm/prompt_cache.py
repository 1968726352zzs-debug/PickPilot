"""6.5 显式缓存选择与进程内协调。按调研隔离，只登记短期统计，不保留任何资料正文。"""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import pairwise
from threading import Lock
from time import monotonic
from uuid import UUID

from pickpilot.core.config.schema import ModelConfig
from pickpilot.core.observability.gateway import CallResult

from .assembly import Assembly
from .cache_policy import CachePlan, Rates, fingerprint
from .context import ContextUsage, TokenBudgetManager, Tokenizers
from .contracts import ModelRequest, ModelRoute
from .prompts import RenderedPrompt
from .registry import capabilities


@dataclass(frozen=True, slots=True)
class _Stats:
    deadline: float = 0
    uses: int = 0
    implicit_hits: int = 0
    implicit_total: int = 0
    # 只有本轮真实回执出现正读量或正写量才登记。过期或重启后必须重新判断。
    active_until: float = 0


class PromptCacheManager:
    def __init__(
        self,
        model: ModelConfig,
        tokenizers: Tokenizers | None = None,
        *,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._model = model
        self._tokenizers = tokenizers
        self._clock = clock
        self._policy = model.context.prompt_cache
        self._seconds = 300 if self._policy.ttl == "5m" else 3600
        self._stats: OrderedDict[bytes, _Stats] = OrderedDict()
        # 预览可在线程池执行，统计在事件循环写回。互斥锁只保护短暂字典操作，不能跨 await。
        self._lock = Lock()
        self._creating: dict[bytes, tuple[asyncio.Event, bytes]] = {}

    def _lookup(self, key: bytes) -> _Stats:
        with self._lock:
            record = self._stats.get(key)
        return record if record and record.deadline > self._clock() else _Stats()

    def turn(
        self,
        assembled: Assembly,
        spec: ModelRequest,
        budget: TokenBudgetManager,
        rendered: RenderedPrompt | None,
    ) -> Assembly:
        view = assembled.view
        head = view.messages[0]
        system = head.content if head.role == "system" else None
        first = view.messages[int(system is not None)]
        edges = assembled.boundaries
        # 只有单条新提问能直接套用模板位置。历史里出现文字相同的旧问题也不能挪用。
        if not edges and first is view.messages[-1] and rendered and first.content == rendered.user:
            edges = rendered.cache_boundaries
        identity = (view.scope.agent_id, assembled.anchor.digest if assembled.anchor else None)
        usage = self.plan(
            assembled.usage,
            budget.route,
            spec,
            system,
            first.content,
            rendered,
            run_id=view.scope.run_id,
            boundaries=edges,
            identity=identity,
            budget=budget,
        )
        return replace(assembled, usage=usage)

    def plan(
        self,
        usage: ContextUsage,
        route: ModelRoute,
        spec: ModelRequest,
        system: str | None,
        user: str,
        rendered: RenderedPrompt | None,
        *,
        run_id: UUID | None = None,
        boundaries: tuple[int, ...] | None = None,
        identity: tuple[str, bytes | None] | None = None,
        budget: TokenBudgetManager | None = None,
    ) -> ContextUsage:
        """预算组装完成后再选策略。纯预览不创建本地记录，也不会向供应商发送预热请求。"""
        policy = self._policy
        if policy.mode == "implicit":
            return usage
        if not capabilities(route.model).explicit_cache:
            return replace(usage, cache=CachePlan("unsupported"))
        if route.image_count:
            return replace(usage, cache=CachePlan("unsafe_prefix"))
        if boundaries is None:
            boundaries = rendered.cache_boundaries if rendered else ()
        if not boundaries:
            return replace(usage, cache=CachePlan("no_prefix"))
        if budget is None:
            budget = TokenBudgetManager(self._model, route, tokenizers=self._tokenizers)
        # 供应商根据从开头累积到各段末尾的 Token 数判断，短的商品段可并入后面较长的评论。
        # 多个断点仅计一次最长前缀。实际能否满足起缓存门槛，以回执为准。
        lengths = [
            (end, min(usage.estimated_input_tokens, usage.system_tokens + budget.count(user[:end])))
            for end in boundaries
        ]
        # 不能让某段分词失败后的字节估算比更长的段还大，再用较小值预留整段费用。
        if (
            usage.counter == "fallback"
            or budget.counter == "fallback"
            or any(left[1] > right[1] for left, right in pairwise(lengths))
        ):
            return replace(usage, counter="fallback", cache=CachePlan("unverified"))
        tokens = lengths[-1][1]
        offsets = tuple(end for end, size in lengths if size >= policy.min_prefix_tokens)
        if not offsets:
            return replace(usage, cache=CachePlan("short_prefix", prefix_tokens=tokens))
        signature = fingerprint(system, user, offsets)
        # 实际请求内容相同也要区分调研版本、Agent 实例和商品范围，避免跨选购继承复用预测。
        template = (
            (rendered.version, rendered.common_version, rendered.digest) if rendered else None
        )
        scope = (
            run_id,
            identity,
            route.model,
            route.role,
            route.task_type,
            route.effort,
            template,
            policy.ttl,
        )
        key = sha256(repr(scope).encode() + signature).digest()
        # 统计预测按 Agent 实例隔离。多个实例恰好发送完全相同的前缀时，
        # 同轮仅共享一次短暂的等待信号，不能共享消息、回答或历史命中率。
        wire_scope = (run_id, route.model, route.effort, policy.ttl)
        flight = sha256(repr(wire_scope).encode() + signature).digest()
        stats = self._lookup(key)
        active = stats.active_until > self._clock()
        future = stats.uses if spec.expected_reuses is None else spec.expected_reuses
        plan = CachePlan(
            prefix_tokens=tokens,
            key=key,
            flight=flight,
            signature=signature,
            expected_reuses=future,
            regular_cost=usage.estimated_cost,
            tokenized=usage.counter == "tokenizer",
        )
        tiers = self._model.context.prices.get(route.model, [])
        rates = Rates.for_request(tiers, usage.estimated_input_tokens, policy.ttl)
        if (
            rates is None
            or usage.estimated_cost is None
            or usage.available_cost is None
            or (policy.mode == "auto" and rates.implicit_read is None)
        ):
            return replace(usage, cache=plan.implicit("unpriced"))
        reason = "explicit"
        if policy.mode == "auto":
            if not active and future < policy.min_reuses:
                return replace(usage, cache=plan.implicit("low_reuse"))
            if not rates.profitable(future, stats.implicit_hits, stats.implicit_total, active):
                return replace(usage, cache=plan.implicit("not_profitable"))
            reason = "profitable"
        amount = rates.reserve(usage.estimated_cost, tokens)
        if amount > usage.available_cost:
            return replace(usage, cache=plan.implicit("budget"))
        selected = replace(
            plan, ttl=policy.ttl, offsets=offsets, reason="active" if active else reason
        )
        return replace(usage, cache=selected, estimated_cost=amount)

    def observe(self, plan: CachePlan, result: CallResult) -> None:
        """成功请求才累计历史。缺失回执、拒绝、回放和静态预览都不能制造命中。"""
        if not plan.key or result.status != "succeeded":
            return
        now = self._clock()
        previous = self._lookup(plan.key)
        active = previous.active_until
        hits, total = previous.implicit_hits, previous.implicit_total
        if plan.ttl:
            # 从出发前计时，不能把生成回复和记账花费的时间再加给供应商。
            # 只有明确写入，或明确零写入同时有读取量，才能让同批等待者按已创建继续。
            started = plan.started_at if plan.started_at is not None else now
            expiry = started + self._seconds
            confirmed = (
                result.cache_write_tokens is not None
                and result.cache_write_tokens + (result.cached_input_tokens or 0)
                >= self._policy.min_prefix_tokens
            )
            active = max(active, expiry) if confirmed and expiry > now else 0
        elif result.input_tokens and result.cached_input_tokens is not None:
            # 此处只比较固定前缀，避免长问题冲淡命中率。字节估算无法可靠换算
            # 供应商 Token，遇到正读量时按全段已命中保守比较，档案仍按回执原值统计。
            size = min(result.input_tokens, plan.prefix_tokens)
            total += size
            if result.cached_input_tokens:
                hits += min(size, result.cached_input_tokens) if plan.tokenized else size
        # 从首次观察起按 TTL 开窗，避免一条长期活跃的记录把几天前的调用都计入下个 5 分钟。
        # 真实创建或读取后续期，从这次确认起重新统计复用次数。
        renewed = active > previous.active_until
        deadline = active if renewed else (previous.deadline or now + self._seconds)
        record = _Stats(deadline, 1 if renewed else previous.uses + 1, hits, total, active)
        with self._lock:
            self._stats[plan.key] = record
            self._stats.move_to_end(plan.key)
            while len(self._stats) > self._policy.max_entries:
                self._stats.popitem(last=False)

    @asynccontextmanager
    async def coordinate(self, plan: CachePlan) -> AsyncIterator[CachePlan]:
        """相同前缀首次创建时只放行一个。跟随者只等创建确认，每个问题仍独立授权和回答。"""
        if not plan.ttl:
            yield plan
            return
        pending = self._creating.get(plan.flight)
        if pending is not None:
            event, owner = pending
            waited = replace(plan, waited=True)
            try:
                await asyncio.wait_for(event.wait(), timeout=self._policy.wait_seconds)
            except TimeoutError:
                waited = waited.implicit("wait_timeout")
            else:
                if self._lookup(owner).active_until <= self._clock():
                    waited = waited.implicit("unconfirmed")
                else:
                    waited = replace(waited, reason="active")
            yield replace(waited, started_at=self._clock())
            return
        if self._lookup(plan.key).active_until > self._clock():
            yield replace(plan, reason="active", started_at=self._clock())
            return
        if plan.reason == "active" and self._policy.mode == "auto":
            # 在线程池预览到实际发送之间过期时，不再假设能按读取价复用。
            yield plan.implicit("unconfirmed")
            return
        if len(self._creating) >= self._policy.max_entries:
            yield plan.implicit("too_many")
            return
        # 登记与首次 await 之间没有切换点。异常和取消也必须唤醒正在等待的任务。
        event = asyncio.Event()
        self._creating[plan.flight] = (event, plan.key)
        try:
            yield replace(plan, started_at=self._clock())
        finally:
            self._creating.pop(plan.flight, None)
            event.set()
