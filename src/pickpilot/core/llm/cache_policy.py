"""显式前缀的发送约束与计价。这里不访问网络，也不在本地保存模型的回答。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, Decimal, localcontext
from hashlib import sha256
from typing import Any, Literal

from pickpilot.core.config.schema import PriceTier
from pickpilot.core.exceptions import ContextError
from pickpilot.core.observability.gateway import CallResult

type TTL = Literal["5m", "1h"]


def fingerprint(system: str | None, text: str, offsets: tuple[int, ...]) -> bytes:
    """把分块位置和系统指令一起纳入指纹。只改变末尾问题时，前缀保持相同。"""
    digest = sha256(str((len(system or ""), offsets)).encode())
    digest.update((system or "").encode())
    digest.update(text[: offsets[-1]].encode())
    return digest.digest()


@dataclass(frozen=True, slots=True)
class CachePlan:
    """每次预览重新计算。只允许内部组装器提供位置，不公开接受调用方自定的断点。"""

    reason: str = "implicit"
    ttl: TTL | None = None
    prefix_tokens: int = 0
    expected_reuses: int = 0
    waited: bool = False
    started_at: float | None = field(default=None, repr=False)
    tokenized: bool = field(default=False, repr=False)
    offsets: tuple[int, ...] = field(default=(), repr=False)
    key: bytes = field(default=b"", repr=False)
    flight: bytes = field(default=b"", repr=False)
    signature: bytes = field(default=b"", repr=False)
    regular_cost: Decimal | None = field(default=None, repr=False)

    @property
    def mode(self) -> str:
        return "explicit" if self.ttl else "implicit"

    def implicit(self, reason: str) -> CachePlan:
        return replace(self, reason=reason, ttl=None, offsets=())

    def routing(self) -> dict[str, object]:
        # 指纹、前缀原文、局部身份和偏移量都不进入日志。
        info: dict[str, object] = {
            "prompt_cache_mode": self.mode,
            "cache_reason": self.reason,
            "cache_prefix_tokens": self.prefix_tokens,
            "cache_expected_reuses": self.expected_reuses,
            "cache_breakpoints": len(self.offsets),
            "cache_waited": self.waited,
        }
        if self.ttl:
            info["cache_ttl"] = self.ttl
        return info

    def messages(self, original: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.ttl is None:
            return original
        # 断点包含前面的所有消息，只允许 system 后紧接第一条纯文本 user。
        # 再核对一次实际发送视图，防止后续增加图片、工具或改动模板后仍沿用旧位置。
        system = original[0]["content"] if original and original[0]["role"] == "system" else None
        index = int(system is not None)
        user = original[index] if index < len(original) else {}
        text = user.get("content")
        if (
            user.get("role") != "user"
            or not isinstance(text, str)
            or (system is not None and not isinstance(system, str))
            or not 1 <= len(self.offsets) <= 4
            or not 0 < self.offsets[0] <= self.offsets[-1] <= len(text)
            or tuple(sorted(set(self.offsets))) != self.offsets
            or fingerprint(system, text, self.offsets) != self.signature
        ):
            raise ContextError("显式缓存的前缀与最终消息不一致，请重新组装")
        start = 0
        blocks: list[dict[str, Any]] = []
        for end in self.offsets:
            blocks.append(
                {
                    "type": "text",
                    "text": text[start:end],
                    "prompt_cache_breakpoint": {"mode": "explicit"},
                }
            )
            start = end
        if start < len(text):
            blocks.append({"type": "text", "text": text[start:]})
        return [*original[:index], {**user, "content": blocks}, *original[index + 1 :]]


def tier_for(tiers: list[PriceTier], tokens: int) -> PriceTier | None:
    return next((tier for tier in tiers if tokens <= tier.up_to), None)


def _write_price(tier: PriceTier, ttl: TTL) -> Decimal | None:
    value = tier.cache_write_5m_per_million if ttl == "5m" else tier.cache_write_1h_per_million
    return Decimal(str(value)) if value is not None else None


@dataclass(frozen=True, slots=True)
class Rates:
    ordinary: Decimal
    read: Decimal
    write: Decimal
    implicit_read: Decimal | None

    @classmethod
    def for_request(cls, tiers: list[PriceTier], tokens: int, ttl: TTL) -> Rates | None:
        # 实际用量可能比本地估算低。所有可能落入的低档位都要有对应价格，不能跨空档借价。
        for tier in tiers:
            write = _write_price(tier, ttl)
            if write is None or tier.cache_read_per_million is None:
                return None
            if tokens <= tier.up_to:
                implicit = tier.implicit_read_per_million
                return cls(
                    Decimal(str(tier.input_per_million)),
                    Decimal(str(tier.cache_read_per_million)),
                    write,
                    Decimal(str(implicit)) if implicit is not None else None,
                )
        return None

    def reserve(self, ordinary_cost: Decimal, prefix_tokens: int) -> Decimal:
        # 即使上次命中过，这次也可能需要重建。整次输出和动态部分仍按正常价格预留。
        with localcontext() as ctx:
            ctx.prec = 40
            ctx.rounding = ROUND_CEILING
            extra = max(self.write, self.read, self.ordinary) - self.ordinary
            return ordinary_cost + extra * prefix_tokens / 1_000_000

    def profitable(
        self, future: int, implicit_hits: int, implicit_total: int, active: bool
    ) -> bool:
        """比较同样次数下的前缀费用。动态问题和输出相同，在两边相消。"""
        if self.implicit_read is None:
            return False
        # 首次无样本时，只按本次普通输入、后续全部隐式命中估计，避免高估节省。
        # 有数据后用同轮同前缀的实际隐式读取占比，绝不套用其他任务的命中率。
        with localcontext() as ctx:
            ctx.prec = 50
            if implicit_total:
                ratio = Decimal(implicit_hits) / implicit_total
                baseline = (future + 1) * (
                    self.ordinary + ratio * (self.implicit_read - self.ordinary)
                )
            else:
                baseline = (
                    self.implicit_read if active else self.ordinary
                ) + future * self.implicit_read
            return (self.read if active else self.write) + future * self.read < baseline


def with_costs(result: CallResult, tiers: list[PriceTier], plan: CachePlan) -> CallResult:
    """按回执实际输入重新选档。只给出输入费用估算，不能用它覆盖供应商金额或核销账本。"""
    total, read, write = result.input_tokens, result.cached_input_tokens, result.cache_write_tokens
    if total is None or read is None:
        return result
    tier = tier_for(tiers, total)
    if tier is None:
        return result
    if plan.ttl is None:
        if write:
            return result
        write = 0
        write_price = Decimal(0)
        read_rate = tier.implicit_read_per_million
    else:
        if write is None:
            return result
        rate = _write_price(tier, plan.ttl)
        if rate is None:
            return result
        write_price = rate
        read_rate = tier.cache_read_per_million
    if read_rate is None or read + write > total:
        return result
    with localcontext() as ctx:
        ctx.prec = 50
        base = Decimal(str(tier.input_per_million))
        read_cost = Decimal(str(read_rate)) * read / 1_000_000
        write_cost = write_price * write / 1_000_000
        # 总输入已包含读和写，只有剩余部分按普通输入价计算。首次写入可能导致负节省。
        price = base * (total - read - write) / 1_000_000 + read_cost + write_cost
        return replace(
            result,
            cache_costs={
                "cache_read_cost": read_cost,
                "cache_write_cost": write_cost,
                "estimated_input_cost": price,
                "estimated_savings": base * total / 1_000_000 - price,
            },
        )
