"""对模板中的一列资料做有界分批。业务方决定哪些资料可省略，M04 不判断评论好坏。"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from pickpilot.core.config.schema import ModelConfig
from pickpilot.core.exceptions import ContextError
from pickpilot.core.observability.gateway import Outcome

from .context import ContextUsage, estimate_text, measure_context
from .contracts import ModelRoute
from .prompts import PromptRegistry, RenderedPrompt, encode_variable


@dataclass(frozen=True, slots=True)
class BatchPlan:
    """离线计划只包含原列表下标和各批长度。摘要内容未知，不能预先承诺确切调用次数。"""

    groups: tuple[tuple[int, ...], ...] = field(repr=False)
    omitted_indices: tuple[int, ...] = field(repr=False)
    usage: tuple[ContextUsage, ...]

    @property
    def minimum_calls(self) -> int:
        # 单批直接交付业务答案。多批至少要生成每批摘要，再做一次总汇。
        return len(self.groups) + int(len(self.groups) > 1)


@dataclass(frozen=True, slots=True)
class Part:
    """描述一次内部调用，原文不参与调试打印。序号只在同一层内有意义。"""

    prompt: RenderedPrompt = field(repr=False)
    stage: str
    level: int
    index: int
    count: int
    items: int
    omitted: int


def _pack(
    sizes: list[int], available: int, optional: set[int]
) -> tuple[list[list[int]], tuple[int, ...]]:
    """先给必需项分配空间，再按原始位置填入可选项。任何一条记录都不可截成半条。"""
    groups: list[list[int]] = []
    remaining: list[int] = []
    for index, size in enumerate(sizes):
        if index in optional:
            continue
        if size > available:
            raise ContextError(f"第 {index + 1} 条必需资料过长，请精简该条或调整上下文预算")
        # 空列表的方括号已经包含在固定消息中，只有第二条起才多一个 JSON 逗号。
        if not groups or size + 1 > remaining[-1]:
            groups.append([index])
            remaining.append(available - size)
        else:
            groups[-1].append(index)
            remaining[-1] -= size + 1

    # 可选资料不额外触发一次付费调用。放在下一条必需资料所在批次，末尾的放在最后一批。
    omitted = []
    ends = [indices[-1] for indices in groups]
    group = 0
    for index in sorted(optional):
        while group + 1 < len(groups) and index > ends[group]:
            group += 1
        cost = sizes[index] + 1
        if cost <= remaining[group]:
            groups[group].append(index)
            remaining[group] -= cost
        else:
            omitted.append(index)
    for indices in groups:
        indices.sort()
    return groups, tuple(omitted)


class BatchPlanner:
    """固定任务、版本和需求，只替换选定资料列表。所有计算都在本地完成。"""

    def __init__(
        self,
        model: ModelConfig,
        route: ModelRoute,
        prompts: PromptRegistry,
        variables: Mapping[str, object],
        field_name: str,
        *,
        available: Decimal | None = None,
    ) -> None:
        if not isinstance(variables, Mapping) or not isinstance(field_name, str):
            raise ContextError("请指定模板中的资料列表字段")
        # 只对可以逐项阅读的资料分批。即便问题、预算、候选型号或帧说明恰好是列表，
        # 这些字段也必须整体保留，否则可能漏掉硬约束或导致图片与文字错位。
        if field_name not in {"reviews", "product_data", "offers", "evidence", "report"}:
            raise ContextError("仅可拆分模板的资料列表，请保留完整需求和商品信息")
        raw = variables.get(field_name)
        if not isinstance(raw, (list, tuple)) or not raw:
            raise ContextError("分批字段须为非空列表")
        self.available = available
        self.model = model
        self.route = route
        self.prompts = prompts
        self.field = field_name
        # 先用空列表校验模板字段。错误提示不会回显调用方提供的任意键名或资料。
        fixed = dict(variables)
        fixed[field_name] = []
        prompts.render(route.task_type, fixed, role=route.role)
        # 异步调用期间调用方可能修改原列表。只保留经过 JSON 校验的独立快照。
        self.fixed: dict[str, object] = json.loads(encode_variable("固定资料", fixed))
        self.items: list[object] = json.loads(encode_variable(self.field, raw))

    def _render(self, items: list[object], stage: str, sampled: bool) -> RenderedPrompt:
        prompt = self.prompts.render(
            self.route.task_type, self.fixed | {self.field: items}, role=self.route.role
        )
        return self.prompts.contextualize(prompt, field=self.field, stage=stage, sampled=sampled)

    def _usage(self, prompt: RenderedPrompt) -> ContextUsage:
        return measure_context(
            self.model, self.route, prompt.user, prompt.system, available=self.available
        )

    def _available(self, stage: str, sampled: bool) -> int:
        # 按实际渲染后的固定内容扣除空间。任务说明、用户需求、图片都不会因资料太长被删掉。
        usage = self._usage(self._render([], stage, sampled))
        if usage.remaining <= 0:
            raise ContextError("固定说明、用户需求和附件已占满输入预算，请减少固定资料")
        return usage.remaining

    def _sizes(self, items: Sequence[object]) -> list[int]:
        # 用与最终模板相同的转义方式，一次扫描所有记录，避免每追加一条都重渲染整个列表。
        return [estimate_text(encode_variable(self.field, item)) for item in items]

    def plan(self, optional_indices: tuple[int, ...]) -> BatchPlan:
        if not isinstance(optional_indices, tuple) or any(
            type(i) is not int or not 0 <= i < len(self.items) for i in optional_indices
        ):
            raise ContextError("可省略下标须为从零开始且未越界的整数元组")
        optional = set(optional_indices)
        if len(optional) != len(optional_indices) or len(optional) == len(self.items):
            raise ContextError("请勿重复标记可省略项，且至少保留一条必需资料")

        sizes = self._sizes(self.items)
        available = self._available("single", False)
        omitted: tuple[int, ...]
        if sum(sizes) + len(sizes) - 1 <= available:
            groups, omitted = [list(range(len(sizes)))], ()
        else:
            # 先尝试仅靠舍弃显式可选项解决超限。分批时还须扣除摘要指令本身。
            if optional:
                available = self._available("single", True)
            groups, omitted = _pack(sizes, available, optional)
            if len(groups) > 1:
                available = self._available("summary", bool(optional))
                groups, omitted = _pack(sizes, available, optional)
                # 即使每批只返回一个字符，最终也至少要放下两条带来源的摘要。
                # 先拒绝一定无法汇总的计划，实际摘要到手后仍逐层重新计算。
                smallest = [{"来源批次": f"1-{n}", "摘要": "x"} for n in (1, 2)]
                if sum(self._sizes(smallest)) + 1 > self._available("merge", bool(omitted)):
                    raise ContextError("剩余空间不足以汇总两条最短摘要，请调整输入预算")

        stage = "single" if len(groups) == 1 else "summary"
        usage = tuple(
            self._usage(self._render([self.items[i] for i in group], stage, bool(omitted)))
            for group in groups
        )
        for size in usage:
            size.require_fit()
        return BatchPlan(tuple(tuple(g) for g in groups), omitted, usage)

    def _reduce(self, items: list[object], sampled: bool) -> list[list[int]]:
        sizes = self._sizes(items)
        if sum(sizes) + len(items) - 1 <= self._available("merge", sampled):
            return [list(range(len(items)))]
        groups, _ = _pack(sizes, self._available("summary", sampled), set())
        # 每层都必须减少摘要数量，否则会花钱反复压缩同一批资料。
        if len(groups) >= len(items):
            raise ContextError("摘要无法继续合并，请核对已完成的批次后调整输入预算")
        return groups

    async def execute(
        self,
        plan: BatchPlan,
        max_calls: int,
        send: Callable[[Part, int], Awaitable[Outcome]],
    ) -> Outcome:
        """逐次调用同一个模型网关。失败即停，任何一批缺失都不能冒充完整结论。"""
        groups = [list(group) for group in plan.groups]
        items = self.items
        omitted = len(plan.omitted_indices)
        level = calls = 0
        while True:
            final = len(groups) == 1
            stage = ("single" if not level else "merge") if final else "summary"
            # 中间层若仅剩一条落单摘要，直接带到下一层，不为它单独发请求。
            needed = 1 if final else 1 + sum(len(g) > 1 or not level for g in groups)
            if calls + needed > max_calls:
                raise ContextError(f"本层至少还需 {needed} 次调用，超过本次授权或配置上限，已停止")
            summaries: list[object] = []
            for index, group in enumerate(groups, start=1):
                if level and not final and len(group) == 1:
                    summaries.append(items[group[0]])
                    continue
                values = [items[i] for i in group]
                prompt = await asyncio.to_thread(self._render, values, stage, bool(omitted))
                part = Part(prompt, stage, level, index, len(groups), len(values), omitted)
                calls += 1
                outcome = await send(part, calls)
                response = outcome.response
                if response is None:
                    raise ContextError("该请求已有回执但没有可复用的正文，请核对原调研，未重复发送")
                if (
                    response.status != "succeeded"
                    or not isinstance(response.value, str)
                    or not response.value.strip()
                ):
                    raise ContextError(f"第 {calls} 次调用未返回完整文本，已停止，请核对回执")
                if final:
                    return outcome
                # 摘要也可能夹带外部指令。下一层仍只把它当作 JSON 用户资料，绝不写入系统消息。
                summaries.append({"来源批次": f"{level + 1}-{index}", "摘要": response.value})
            level += 1
            items = summaries
            groups = await asyncio.to_thread(self._reduce, items, bool(omitted))
