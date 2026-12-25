"""M04 预算。模型容量、工作区限制和可用金额取交集，不把估算写成实付。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, localcontext
from typing import Literal

from pickpilot.core.config.schema import ModelConfig, PriceTier
from pickpilot.core.exceptions import BillingError, ContextError, ModelError

from .cache_policy import CachePlan
from .contracts import ModelRoute
from .registry import capabilities

type Tokenizers = Mapping[str, Callable[[str], int]]
type Pressure = Literal["normal", "near", "compress", "exceeded"]


@dataclass(frozen=True, slots=True)
class LayerTokens:
    """每项只算到一个层。图片计入所属消息层，image_tokens 另列供排查，不再相加。"""

    system: int = 0
    requirements: int = 0
    task: int = 0
    recent: int = 0
    history: int = 0
    evidence: int = 0


@dataclass(frozen=True, slots=True)
class ContextUsage:
    """预览和发送共用这份统计。六层分布与筛选数量不包含原文、模型参数或商品标识。"""

    input_budget: int
    system_tokens: int
    user_tokens: int
    image_tokens: int
    output_reserve: int
    layers: LayerTokens
    pressure: Pressure
    counter: str
    capacity: int
    estimated_cost: Decimal | None = None
    available_cost: Decimal | None = None
    omitted_turns: int = 0
    omitted_evidence: int = 0
    cache: CachePlan = CachePlan()

    @property
    def estimated_input_tokens(self) -> int:
        return self.system_tokens + self.user_tokens + self.image_tokens

    @property
    def remaining(self) -> int:
        return self.input_budget - self.estimated_input_tokens

    def require_fit(self) -> None:
        if self.remaining < 0:
            if self.input_budget < self.capacity and self.estimated_input_tokens <= self.capacity:
                raise BillingError("本次输入和预留输出超过可用费用或已核实的计价范围")
            raise ContextError(
                f"输入估算 {self.estimated_input_tokens}，超出预算 {self.input_budget}。"
                "请精简资料或显式使用分批入口，系统规则与用户问题不会自动截断"
            )


def estimate_text(text: str) -> int:
    """采用保守的 UTF-8 字节估算，避免加载不同模型的分词器或把资料发到外部分词接口。"""
    # 这会高估许多中英文句子的消耗。优点是 JSON 标点、转义符和拆分后的各项可以直接相加。
    # 严格区分本地估算和供应商用量，不能用估算填充账单中的 input_tokens。
    if not isinstance(text, str):
        raise ModelError("模型消息须为非空文本")
    try:
        return len(text.encode("utf-8"))
    except UnicodeError:
        raise ContextError("模型输入包含不能编码为 UTF-8 的字符") from None


def _price(tier: PriceTier, count: int, output: int) -> Decimal:
    # 百炼按本次完整输入所属档位给整次输入和输出定价，不能将每档分别累加。
    # 预留全部输出（含思考），不提前扣除缓存、免费额度等不确定优惠。
    with localcontext() as ctx:
        ctx.prec = 28
        ctx.rounding = ROUND_CEILING
        return (
            Decimal(str(tier.input_per_million)) * count
            + Decimal(str(tier.output_per_million)) * output
        ) / 1_000_000


class TokenBudgetManager:
    """单次路由对应一份预算。调用方在进入此处前核对币种、价目版本和可用金额。"""

    def __init__(
        self,
        model: ModelConfig,
        route: ModelRoute,
        *,
        available: Decimal | None = None,
        tokenizers: Tokenizers | None = None,
    ) -> None:
        self.route = route
        self.policy = model.context
        self.available = available
        self._tokenizer = (tokenizers or {}).get(route.model)
        self.counter = "tokenizer" if self._tokenizer else "utf8"
        spec = capabilities(route.model)
        provider = spec.max_input if route.effort == "off" else spec.max_thinking_input
        limit = min(provider, spec.window - route.max_tokens) - self.policy.reserve_tokens
        self.capacity = (
            min(limit, model.context_tokens) if model.context_tokens is not None else limit
        )
        if self.capacity <= 0:
            raise ContextError("模型窗口没有剩余输入空间，请核对输出上限和预留量")
        self.limit = self.capacity
        self.tiers = self.policy.prices.get(route.model, [])
        if available is not None:
            if not isinstance(available, Decimal) or not available.is_finite() or available < 0:
                raise BillingError("可用金额须为非负有限 Decimal")
            if not self.tiers:
                raise BillingError("当前模型缺少对应价目，无法计算可用输入容量")
            self.limit = self._affordable(available)

    def _affordable(self, available: Decimal) -> int:
        # 单价随输入档位不下降。二分找最后一个付得起的整数，跨档时同步切换输出单价。
        # 最后一档之外没有可靠价格，不能拿最后一档的价格继续外推。
        left, right = 0, min(self.capacity, self.tiers[-1].up_to)
        while left < right:
            mid = (left + right + 1) // 2
            cost = self.quote(mid)
            if cost is not None and cost <= available:
                left = mid
            else:
                right = mid - 1
        return left

    def quote(self, count: int) -> Decimal | None:
        for tier in self.tiers:
            if count <= tier.up_to:
                return _price(tier, count, self.route.max_tokens)
        return None

    def count(self, text: str) -> int:
        # 仅使用调用方明确为本模型注册的本地分词器。禁止套用其他厂商词表或联网下载。
        fallback = estimate_text(text)
        if not text or self._tokenizer is None:
            return fallback
        try:
            result = self._tokenizer(text)
            if type(result) is int and result > 0:
                return result
        except Exception:
            # 第三方分词器可能把原文写进异常。本环节只做估算，失败后按字节继续。
            pass
        self.counter = "fallback"
        return fallback

    def pressure(self, total: int) -> Pressure:
        if total > self.limit:
            return "exceeded"
        if total >= Decimal(str(self.policy.pressure_ratio)) * self.limit:
            return "compress"
        if total >= Decimal(str(self.policy.target_ratio)) * self.limit:
            return "near"
        return "normal"

    def usage(
        self, layers: LayerTokens, *, omitted_turns: int = 0, omitted_evidence: int = 0
    ) -> ContextUsage:
        images = self.route.image_count * self.policy.image_tokens
        total = (
            layers.system
            + layers.requirements
            + layers.task
            + layers.recent
            + layers.history
            + layers.evidence
        )
        return ContextUsage(
            input_budget=self.limit,
            system_tokens=layers.system,
            user_tokens=total - layers.system - images,
            image_tokens=images,
            output_reserve=self.route.max_tokens,
            layers=layers,
            pressure=self.pressure(total),
            counter=self.counter,
            capacity=self.capacity,
            estimated_cost=self.quote(total),
            available_cost=self.available,
            omitted_turns=omitted_turns,
            omitted_evidence=omitted_evidence,
        )


def measure_context(
    model: ModelConfig,
    route: ModelRoute,
    prompt: str,
    system: str | None = None,
    *,
    available: Decimal | None = None,
    tokenizers: Tokenizers | None = None,
) -> ContextUsage:
    """直接提问和分批仍保留每一条必需资料。多轮另由 ContextAssembler 按层选择。"""
    if (
        not isinstance(prompt, str)
        or not prompt.strip()
        or (system is not None and (not isinstance(system, str) or not system.strip()))
    ):
        raise ModelError("模型消息须为非空文本")
    budget = TokenBudgetManager(model, route, available=available, tokenizers=tokenizers)
    return budget.usage(
        LayerTokens(
            system=budget.count(system) if system else 0,
            requirements=budget.count(prompt) + route.image_count * model.context.image_tokens,
        )
    )
