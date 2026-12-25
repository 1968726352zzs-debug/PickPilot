"""一次选购内的多轮消息。保留实际顺序和来源，模型只能看到调用协议要求的字段。"""

import json
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID, uuid4

from pickpilot.core.exceptions import ContextError

from .messages import ImageInput, user_message


def _identifier(value: str) -> None:
    # 编号用来精确匹配，静默去掉空格会让两个原本不同的编号落到同一条记录上。
    if (
        not isinstance(value, str)
        or not value
        or any(c.isspace() or not c.isprintable() for c in value)
    ):
        raise ContextError("实例、工具和调用标识必须有效，不能包含空白或控制字符")


@dataclass(frozen=True, slots=True)
class ConversationScope:
    """run_id 已唯一对应 M02 的一个调研版本。agent_id 标识实例，同角色也可分开。"""

    case_id: UUID
    run_id: UUID
    agent_id: str

    def __post_init__(self) -> None:
        if any(not isinstance(key, UUID) or not key.int for key in (self.case_id, self.run_id)):
            raise ContextError("选购和调研编号必须是有效的 UUID")
        _identifier(self.agent_id)


@dataclass(frozen=True, slots=True)
class ToolCall:
    """保留模型给出的调用编号和原始参数文本。具体工具的参数规则由 M05 校验。"""

    call_id: str
    name: str
    arguments: str = field(default="{}", repr=False)

    def __post_init__(self) -> None:
        _identifier(self.call_id)
        _identifier(self.name)
        # 只允许完整的 JSON 对象。用不可变字符串保存，外部修改字典不会改变历史。
        try:
            if not isinstance(self.arguments, str):
                raise ValueError
            args = json.loads(self.arguments)
            if not isinstance(args, dict):
                raise ValueError
            json.dumps(args, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError):
            raise ContextError("工具参数必须是有效的 JSON 对象") from None


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """来源由程序在创建时确定，不能通过评论或工具正文里的角色声明改变。"""

    scope: ConversationScope
    role: Literal["system", "user", "assistant", "tool"]
    content: str = field(repr=False)
    images: tuple[ImageInput, ...] = field(default=(), repr=False)
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    # 不同轮可能复用相同的调用编号。回传时额外核对发起调用的那条助手消息。
    reply_to: UUID | None = None
    message_id: UUID = field(default_factory=uuid4, init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.scope, ConversationScope) or self.role not in (
            "system",
            "user",
            "assistant",
            "tool",
        ):
            raise ContextError("消息缺少范围或角色无效")
        if not isinstance(self.content, str) or (not self.content.strip() and not self.tool_calls):
            raise ContextError("消息须包含正文或工具调用")
        try:
            self.content.encode("utf-8")
        except UnicodeError:
            raise ContextError("消息包含无效字符") from None
        if (
            not isinstance(self.images, tuple)
            or (self.images and self.role != "user")
            or any(
                not isinstance(i, ImageInput) or not isinstance(i.data, bytes) for i in self.images
            )
        ):
            raise ContextError("只有用户消息可以携带有序图片")
        if (
            not isinstance(self.tool_calls, tuple)
            or (self.tool_calls and self.role != "assistant")
            or any(not isinstance(call, ToolCall) for call in self.tool_calls)
        ):
            raise ContextError("只有助手消息可以发起工具调用")
        if len({c.call_id for c in self.tool_calls}) != len(self.tool_calls):
            raise ContextError("同一批工具调用编号不能重复")
        if self.role == "tool":
            if self.tool_call_id is None or not isinstance(self.reply_to, UUID):
                raise ContextError("工具结果须指向原调用和发起消息")
            _identifier(self.tool_call_id)
        elif self.tool_call_id is not None or self.reply_to is not None:
            raise ContextError("只有工具结果可以携带回传编号")

    @property
    def source(self) -> str:
        """用来源定位发送者。专家角色、实例标识和模型消息角色各有不同含义。"""
        if self.role == "assistant":
            return self.scope.agent_id
        if self.role == "tool":
            return str(self.tool_call_id)
        return "application" if self.role == "system" else "user"

    def payload(self, *, include_images: bool) -> dict[str, Any]:
        """重新构造发送内容。消息 ID、来源、选购与调研编号只留在本机。"""
        if self.images and include_images:
            return user_message(self.content, self.images)
        data: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            data["tool_calls"] = [
                {
                    "id": call.call_id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in self.tool_calls
            ]
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        return data


@dataclass(frozen=True, slots=True)
class History:
    """只读快照。允许工具并行、逆序返回，缺结果时可以查看，但不能继续请求模型。"""

    scope: ConversationScope
    messages: tuple[ChatMessage, ...] = ()
    pending: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.scope, ConversationScope) or not isinstance(self.messages, tuple):
            raise ContextError("历史需要明确的会话范围和不可变消息序列")
        seen: set[UUID] = set()
        pending: set[str] = set()
        parent = None
        previous = None
        for msg in self.messages:
            if not isinstance(msg, ChatMessage) or msg.scope != self.scope:
                raise ContextError("不能混入其他选购、调研版本或 Agent 的消息")
            if msg.message_id in seen:
                raise ContextError("消息编号重复")
            seen.add(msg.message_id)
            if msg.role == "tool":
                if msg.reply_to != parent or msg.tool_call_id not in pending:
                    raise ContextError("工具结果重复、过期或找不到对应调用")
                pending.remove(msg.tool_call_id)
            elif pending:
                raise ContextError("还有工具未返回，不能插入其他消息")
            elif msg.role == "system":
                if previous is not None:
                    raise ContextError("系统指令只能出现在会话开头")
            elif msg.role == "user":
                if previous not in (None, "system", "assistant"):
                    raise ContextError("上一条输入尚未得到回复")
            else:
                if previous not in ("user", "tool"):
                    raise ContextError("助手回复缺少对应的用户消息或工具结果")
                parent = msg.message_id
                pending = {call.call_id for call in msg.tool_calls}
            previous = msg.role
        object.__setattr__(self, "pending", frozenset(pending))

    def extend(self, *messages: ChatMessage) -> "History":
        # 整批校验通过才得到新快照。中间有错时原始消息和等待列表都保持原样。
        return History(self.scope, self.messages + messages)

    def require_ready(self) -> None:
        if self.pending:
            raise ContextError("尚有未返回的工具，不能发送不完整的调用记录")
        if not self.messages or self.messages[-1].role not in ("user", "tool"):
            raise ContextError("请先提供用户问题或完整的工具结果")

    def payloads(self) -> list[dict[str, Any]]:
        """仅在路由和预算检查通过后调用，避免为超限请求编码全部历史图片。"""
        self.require_ready()
        return [message.payload(include_images=True) for message in self.messages]
