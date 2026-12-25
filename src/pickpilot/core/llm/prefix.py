"""百炼上下文缓存匹配最终请求的相同前缀。本地只记上次固定资料出现的位置，不保留其正文。"""

import json
from dataclasses import dataclass, field, replace
from hashlib import sha256
from uuid import UUID

from .contracts import ModelRoute
from .history import ChatMessage


@dataclass(frozen=True, slots=True)
class PrefixAnchor:
    """只有已成功提交的对话才能提供这个位置。它不是百炼的缓存凭证或命中证明。"""

    user_id: UUID
    digest: bytes = field(repr=False)


def project_prefix(
    previous: tuple[ChatMessage, ...],
    current: tuple[ChatMessage, ...],
    *,
    stable: list[tuple[int, str, str]],
    dynamic: list[str],
    anchor: PrefixAnchor | None,
    route: ModelRoute,
    products: tuple[str, ...],
    skus: tuple[str, ...],
) -> tuple[tuple[ChatMessage, ...], PrefixAnchor | None, tuple[int, ...]]:
    """只改变本次发送视图。历史原话、图片、工具调用和并行返回的顺序都不改。"""
    messages = list(previous + current)
    current_index = len(previous)
    fixed_index = current_index
    next_anchor = None
    boundaries: tuple[int, ...] = ()

    if stable:
        # 6.4 已按原优先级选完资料。此时再按唯一引用排序，不能改变预算不足时的取舍。
        # 规格排在评测资料之前，后续新增评测时，前一段仍有机会命中。
        ordered = sorted(stable)
        fixed = "".join(line for _, _, line in ordered)
        # 会话范围由存储层隔离。相同范围内切换任务、模型、商品或规格也要重新定位。
        identity = (route.model, route.task_type, route.role, sorted(products), sorted(skus))
        signature = sha256(json.dumps(identity, ensure_ascii=False).encode())
        signature.update(fixed.encode())
        digest = signature.digest()
        if anchor is not None and anchor.digest == digest:
            # 只能挂回当时确实发送过这些资料的用户消息。旧轮被裁掉时从本轮重新开始。
            for i, msg in enumerate(previous):
                if msg.role == "user" and msg.message_id == anchor.user_id:
                    fixed_index = i
                    break
        target = messages[fixed_index]
        next_anchor = PrefixAnchor(target.message_id, digest)
        # 断点覆盖请求开头到此处的全部信息。旧用户消息、工具结果和图片不能夹在固定段之前。
        # 位置由组装过程直接给出，用户粘贴的假标签、分隔符都不构成缓存边界。
        if fixed_index == 0 and not target.images:
            spec_end = sum(len(line) for rank, _, line in ordered if rank == 0)
            boundaries = (spec_end, len(fixed)) if 0 < spec_end < len(fixed) else (len(fixed),)
        # 资料在 user 角色内，保留原有 external_data 边界，不能混入系统指令。
        if fixed_index == current_index:
            dynamic = [fixed, *dynamic]
        else:
            messages[fixed_index] = replace(target, content=fixed + target.content)

    if dynamic:
        # 最新预算、报价等始终跟当前提问走。工具续答也只修改该轮用户消息的发送副本。
        messages[current_index] = replace(current[0], content="".join(dynamic) + current[0].content)
    return tuple(messages), next_anchor, boundaries
