"""多轮上下文的临时发送视图。按整轮取舍，永远不替换用户的完整工作历史。"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pickpilot.core.exceptions import ContextError

from .context import ContextUsage, LayerTokens, TokenBudgetManager
from .history import ChatMessage, ConversationScope, History
from .messages import ImageInput
from .prefix import PrefixAnchor, project_prefix
from .prompts import encode_variable

type EvidenceKind = Literal["review", "price", "video", "spec", "document"]
type Turn = tuple[ChatMessage, ...]


@dataclass(frozen=True, slots=True)
class ContextEvidence:
    """业务层提供已获准使用的候选资料。商品与规格标识是精确匹配，空值表示通用品类知识。"""

    scope: ConversationScope
    reference: str
    kind: EvidenceKind
    content: str = field(repr=False)
    product_id: str | None = None
    sku_id: str | None = None
    task_type: str | None = None
    role: str | None = None
    expires_at: datetime | None = None
    required: bool = False
    counterexample: bool = False
    # 规格默认固定。报告、评测等只有在业务方确认本轮仍获准使用同一版本时才标为固定。
    stable: bool | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("review", "price", "video", "spec", "document"):
            raise ContextError("未知的证据类别")
        if not isinstance(self.scope, ConversationScope) or not all(
            isinstance(x, str) and x.strip() for x in (self.reference, self.content)
        ):
            raise ContextError("证据缺少有效范围、编号或正文")
        for tag in (self.product_id, self.sku_id, self.task_type, self.role):
            if tag is not None and (not isinstance(tag, str) or not tag.strip()):
                raise ContextError("证据标识无效")
        if type(self.required) is not bool or type(self.counterexample) is not bool:
            raise ContextError("证据保护标记必须为布尔值")
        if self.stable is not None and type(self.stable) is not bool:
            raise ContextError("固定资料标记必须为布尔值")
        if self.stable and (self.kind == "price" or self.expires_at is not None):
            raise ContextError("报价和带有效期的资料不能标记为固定内容")
        if self.expires_at is not None and (
            not isinstance(self.expires_at, datetime) or self.expires_at.utcoffset() is None
        ):
            raise ContextError("证据有效期必须包含时区")

    @property
    def fixed(self) -> bool:
        if self.expires_at is not None or self.kind == "price":
            return False
        return self.kind == "spec" if self.stable is None else self.stable


@dataclass(frozen=True, slots=True)
class TurnContext:
    """程序显式选择本轮需要的资料。传入代表允许筛选未保护的旧轮次；未传时全量保留。"""

    scope: ConversationScope
    # 只读取本版本 inputs 里点名的已确认字段，避免把整份购物记录和隐私直接送给模型。
    requirement_keys: tuple[str, ...] = ()
    task_state: str | None = field(default=None, repr=False)
    summary: str | None = field(default=None, repr=False)
    evidence: tuple[ContextEvidence, ...] = ()
    product_ids: tuple[str, ...] = ()
    sku_ids: tuple[str, ...] = ()
    # 指向一条消息即保护它所在的整轮，包括截图、并行调用和对应结果。
    protected: tuple[UUID, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.scope, ConversationScope):
            raise ContextError("资料需要指定选购、调研版本和 Agent 实例")
        for items in (self.requirement_keys, self.product_ids, self.sku_ids):
            if not isinstance(items, tuple) or not all(
                isinstance(s, str) and s.strip() for s in items
            ):
                raise ContextError("需求和商品标识必须是非空文本组成的元组")
        if not isinstance(self.protected, tuple) or not all(
            isinstance(i, UUID) for i in self.protected
        ):
            raise ContextError("受保护的消息须使用原始消息编号")
        for text in (self.task_state, self.summary):
            if text is not None and (not isinstance(text, str) or not text.strip()):
                raise ContextError("任务进度和历史摘要须为非空文本")
        if not isinstance(self.evidence, tuple) or any(
            not isinstance(e, ContextEvidence) or e.scope != self.scope for e in self.evidence
        ):
            raise ContextError("不能混用其他对话的证据")
        if len({e.reference for e in self.evidence}) != len(self.evidence):
            raise ContextError("候选证据编号重复，请先核实来源")


# 专项分析只使用相关证据，综合决策允许多种来源。关键反例不被一般品类筛选掩盖。
_RELEVANT = {
    "price_analysis": {"price", "spec", "document"},
    "review_analysis": {"review", "spec", "document"},
    "video_frames": {"video", "spec", "document"},
    "image_analysis": {"video", "spec", "document"},
}


def _groups(history: History) -> list[Turn]:
    """一条 user 到下一条 user 之前是不可拆分的整体。系统指令单独保留。"""
    groups: list[list[ChatMessage]] = []
    for msg in history.messages:
        if msg.role == "system":
            continue
        if msg.role == "user":
            groups.append([])
        groups[-1].append(msg)
    return [tuple(group) for group in groups]


def _pinned(group: Turn, protected: set[UUID]) -> bool:
    return any(m.message_id in protected for m in group)


def history_images(
    history: History, context: TurnContext | None, *, continuing: bool
) -> tuple[ImageInput, ...]:
    """路由前确定附件集合。启用筛选时旧图片须明确指定，防止无关截图被再次上传。"""
    if context is None:
        return tuple(img for m in history.messages for img in m.images)
    if not isinstance(context, TurnContext) or context.scope != history.scope:
        raise ContextError("本轮资料与当前对话范围不一致")
    protected = set(context.protected)
    if not protected.issubset(m.message_id for m in history.messages):
        raise ContextError("当前历史中找不到需要保护的消息")
    groups = _groups(history)
    return tuple(
        img
        for i, group in enumerate(groups)
        if _pinned(group, protected) or (continuing and i == len(groups) - 1)
        for m in group
        for img in m.images
    )


@dataclass(frozen=True, slots=True)
class Assembly:
    view: History = field(repr=False)
    usage: ContextUsage
    # 发送前复查临近到期的报价，避免预览有效但排队期间已经失效。
    expires_at: datetime | None = None
    anchor: PrefixAnchor | None = field(default=None, repr=False)
    boundaries: tuple[int, ...] = ()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ContextAssembler:
    """先留下必需信息，再按关联程度、时间顺序和剩余空间选入完整资料。"""

    def __init__(self, budget: TokenBudgetManager) -> None:
        self.budget = budget

    def _eligible(self, e: ContextEvidence, ctx: TurnContext, now: datetime) -> bool:
        route = self.budget.route
        same = (
            (not e.product_id or not ctx.product_ids or e.product_id in ctx.product_ids)
            and (not e.sku_id or not ctx.sku_ids or e.sku_id in ctx.sku_ids)
            and (not e.task_type or e.task_type == route.task_type)
            and (not e.role or e.role == route.role)
        )
        if not same:
            if e.required:
                raise ContextError("必需证据与当前商品、规格或任务不匹配")
            return False
        if (e.expires_at is not None and now >= e.expires_at) or (
            e.kind == "price" and e.expires_at is None
        ):
            if e.required or e.counterexample:
                raise ContextError("关键证据已过期或报价缺失有效期，请先复核")
            return False
        kinds = _RELEVANT.get(route.task_type)
        return e.required or e.counterexample or kinds is None or e.kind in kinds

    def assemble(
        self,
        history: History,
        context: TurnContext | None,
        requirements: Mapping[str, object],
        *,
        anchor: PrefixAnchor | None = None,
    ) -> Assembly:
        history.require_ready()
        if context is not None and context.scope != history.scope:
            raise ContextError("本轮资料与当前对话范围不一致")
        ctx = context or TurnContext(history.scope)
        if set(requirements) != set(ctx.requirement_keys):
            raise ContextError("已确认需求与允许使用的字段不一致")
        b = self.budget
        count = b.count
        groups = _groups(history)
        current = groups.pop()
        system = history.messages[:1] if history.messages[0].role == "system" else ()
        pinned = set(ctx.protected)
        if not pinned.issubset(m.message_id for m in history.messages):
            raise ContextError("保护的消息已不在本轮历史中")

        # 记录每层实际占用。序列化的列表含 [] 和消息间的逗号，按每条一枚逗号再补一枚计入。
        layers = dict.fromkeys(LayerTokens.__dataclass_fields__, 0)
        layers["system"] = count(system[0].content) if system else 0
        layers["requirements"] = 1

        def size(msg: ChatMessage) -> int:
            return (
                count(_json(msg.payload(include_images=False)))
                + 1
                + len(msg.images) * b.policy.image_tokens
            )

        for m in current:
            layers["requirements" if m.role == "user" else "evidence"] += size(m)

        dynamic: list[str] = []
        stable: list[tuple[int, str, str]] = []
        deadlines: list[datetime] = []

        def attach(
            layer: str,
            label: str,
            data: object,
            *,
            required: bool,
            fixed_ref: tuple[int, str] | None = None,
        ) -> bool:
            # 先按原规则确定能放下的内容，再决定发送时的位置，每段只记一次预算。
            # 先转义数据边界，再计算该段嵌入 JSON 消息后的实际字节占用。
            line = f"<external_data>{label} {encode_variable('调研资料', data)}</external_data>\n"
            cost = count(_json(line)[1:-1])
            if not required and b.pressure(sum(layers.values()) + cost) in ("compress", "exceeded"):
                return False
            layers[layer] += cost
            if fixed_ref is None:
                dynamic.append(line)
            else:
                stable.append((*fixed_ref, line))
            return True

        if requirements:
            attach(
                "requirements", "本轮已确认需求（优先于旧对话）", dict(requirements), required=True
            )
        if ctx.task_state:
            attach("task", "当前步骤与待办", ctx.task_state, required=True)

        selected: set[int] = set()
        recent = b.policy.recent_tokens
        optional: list[tuple[int, int, str]] = []
        contiguous = True
        for i in reversed(range(len(groups))):
            turn = groups[i]
            pinned_turn = _pinned(turn, pinned)
            if context is not None and not pinned_turn:
                # 没有授权重发旧图时，不跨过该轮去拼更早的对话。否则可能恢复已失效的条件。
                if not contiguous or any(m.images for m in turn):
                    contiguous = False
                    continue
            cost = sum(size(m) for m in turn)
            # 未指定额度时，优先给最近一次完整问答留空间。其余问答在低压力时补充。
            if recent is None:
                is_recent = i == len(groups) - 1
            else:
                is_recent = cost <= recent
                recent = max(0, recent - cost)
            layer = "recent" if is_recent else "history"
            if context is None or pinned_turn:
                selected.add(i)
                layers[layer] += cost
            else:
                optional.append((i, cost, layer))

        now = datetime.now(UTC)
        eligible = [e for e in ctx.evidence if self._eligible(e, ctx, now)]
        used = 0

        def add_evidence(e: ContextEvidence) -> None:
            nonlocal used
            data = {"来源": e.reference, "类型": e.kind, "内容": e.content}
            if e.product_id:
                data["商品"] = e.product_id
            if e.sku_id:
                data["规格"] = e.sku_id
            if e.expires_at:
                data["有效期"] = e.expires_at.isoformat()
            label = "反例" if e.counterexample else "证据"
            if attach(
                "evidence",
                label,
                data,
                required=e.required or e.counterexample,
                fixed_ref=(0 if e.kind == "spec" else 1, e.reference) if e.fixed else None,
            ):
                used += 1
                if e.expires_at:
                    deadlines.append(e.expires_at)

        # 反例和必需证据先占位。近期追问优先于普通证据，旧对话最后补齐。
        for e in eligible:
            if e.required or e.counterexample:
                add_evidence(e)

        def add_turns(tier: str) -> bool:
            for i, cost, layer in optional:
                if layer != tier:
                    continue
                state = b.pressure(sum(layers.values()) + cost)
                if state in ("exceeded", "compress") or (tier == "history" and state != "normal"):
                    # 不能跳过“改到 3000 元”的长轮次后，单独捡回更早的“预算 5000 元”。
                    return False
                selected.add(i)
                layers[layer] += cost
            return True

        recent_complete = add_turns("recent")
        for e in eligible:
            if not (e.required or e.counterexample):
                add_evidence(e)
        if ctx.summary and b.pressure(sum(layers.values())) == "normal":
            attach("history", "已核对的历史摘要", ctx.summary, required=False)
        if recent_complete:
            add_turns("history")

        previous = tuple(m for i, group in enumerate(groups) if i in selected for m in group)
        messages, next_anchor, boundaries = project_prefix(
            previous,
            current,
            stable=stable,
            dynamic=dynamic,
            anchor=anchor,
            route=b.route,
            products=ctx.product_ids,
            skus=ctx.sku_ids,
        )
        view = History(history.scope, system + messages)
        # 分词器按分段估算可能受边界影响。对完整结果复算，若更大则保留差额。
        exact = count(_json([m.payload(include_images=False) for m in messages]))
        images = sum(len(m.images) for m in view.messages)
        if images != b.route.image_count:
            raise ContextError("最终附件与本次路由不一致，请重新规划")
        measured = exact + images * b.policy.image_tokens + layers["system"]
        layers["requirements"] += max(0, measured - sum(layers.values()))
        usage = b.usage(
            LayerTokens(**layers),
            omitted_turns=len(groups) - len(selected),
            omitted_evidence=len(ctx.evidence) - used,
        )
        return Assembly(view, usage, min(deadlines, default=None), next_anchor, boundaries)
