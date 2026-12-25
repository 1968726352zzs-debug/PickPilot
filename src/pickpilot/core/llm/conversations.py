"""按选购、调研版本和 Agent 实例管理本进程的工作历史。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from weakref import WeakValueDictionary

from asyncpg.exceptions import PostgresError  # type: ignore[import-untyped]
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.exceptions import ContextError, RepositoryError
from pickpilot.core.repositories import RunRepository
from pickpilot.core.repositories._shared import WRITABLE

from .history import ChatMessage, ConversationScope, History
from .prefix import PrefixAnchor


@dataclass(frozen=True, slots=True)
class _Snapshot:
    """每个会话只有一份已提交快照。清理历史时自动释放前缀位置，不维护独立资料副本。"""

    history: History
    anchor: PrefixAnchor | None = None


@dataclass(slots=True)
class _Edit:
    history: History
    replay: bool
    anchor: PrefixAnchor | None = None


class ConversationStore:
    """一个 ModelService 一份存储。调用方始终显式指定范围，没有进程共享的“当前话题”。"""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions
        self._histories: dict[ConversationScope, _Snapshot] = {}
        # 只记请求号摘要和该轮开始的位置，不复制历史正文。与会话一起释放。
        self._starts: dict[ConversationScope, dict[bytes, int]] = {}
        # 只有执行中或排队中的协程需要锁。对话清理后无需永久保存每个历史编号。
        self._locks: WeakValueDictionary[ConversationScope, asyncio.Lock] = WeakValueDictionary()

    @asynccontextmanager
    async def _checked(
        self, scope: ConversationScope, *, writing: bool, lock: bool = False
    ) -> AsyncIterator[None]:
        # 与商品和证据仓储使用同一归属检查。父子调研也有各自的版本，禁止自动继承。
        if not isinstance(scope, ConversationScope):
            raise ContextError("请明确指定选购、调研和 Agent 实例")
        try:
            async with self._sessions.begin() as session:
                run = await RunRepository(session).get(scope.case_id, scope.run_id, for_update=lock)
                if writing and run.status not in WRITABLE:
                    raise ContextError("调研已暂停、停止或结束，只能查看历史")
                yield
        except (RepositoryError, SQLAlchemyError, PostgresError, OSError):
            raise ContextError("无法核实选购与调研版本的归属") from None

    async def requirements(
        self, scope: ConversationScope, keys: tuple[str, ...]
    ) -> dict[str, object]:
        """只读取调用方已选中、已确认的本版本字段。不能回退到父版本或整份输入。"""
        try:
            async with self._sessions() as session:
                run = await RunRepository(session).get(scope.case_id, scope.run_id)
                if any(k not in run.inputs or run.inputs[k] is None for k in keys):
                    raise ContextError("当前版本缺少需要保护的已确认条件")
                return {k: run.inputs[k] for k in keys}
        except (RepositoryError, SQLAlchemyError, PostgresError, OSError):
            raise ContextError("无法读取当前选购的调研条件") from None

    async def _snapshot(self, scope: ConversationScope) -> _Snapshot:
        # 预览和正式调用读取同一份不可变历史及位置。预览不会占用位置或写入状态。
        async with self._checked(scope, writing=False):
            return self._histories.get(scope, _Snapshot(History(scope)))

    async def read(self, scope: ConversationScope) -> History:
        """切回旧范围即可恢复。对外只返回对话原文，不包含前缀定位信息。"""
        return (await self._snapshot(scope)).history

    @asynccontextmanager
    async def _edit(
        self, scope: ConversationScope, *, request_id: str | None = None
    ) -> AsyncIterator[_Edit]:
        # 只串行化同一范围的修改。等模型期间释放数据库连接，其他专家照常执行。
        if not isinstance(scope, ConversationScope):
            raise ContextError("请明确指定选购、调研和 Agent 实例")
        lock = self._locks.setdefault(scope, asyncio.Lock())
        async with lock:
            async with self._checked(scope, writing=True):
                committed = self._histories.get(scope, _Snapshot(History(scope)))
                original = committed.history
            key = None
            start = None
            if request_id is not None:
                if not isinstance(request_id, str) or not request_id.strip():
                    raise ContextError("多轮请求需要有效的请求编号")
                try:
                    key = sha256(request_id.encode()).digest()
                except UnicodeError:
                    raise ContextError("请求编号包含无效字符") from None
                start = self._starts.get(scope, {}).get(key)
            # 同号重试按第一次提问之前的历史重建。否则会重复拼入问题和回答，
            # 还可能把早已配对的工具结果误判为“没有待回答的输入”。
            base = original if start is None else History(scope, original.messages[:start])
            edit = _Edit(base, replay=start is not None, anchor=committed.anchor)
            yield edit
            # 上游异常或协程被取消会跳过这里。未取得完整回复时调用方不替换快照。
            if edit.history is not base:
                if edit.history.scope != scope or start is not None:
                    raise ContextError("不能覆盖已提交的历史或写入其他对话")
                # 与暂停/结束共用 M02 的运行行锁。只在最终写入时短暂持有，
                # 状态核对和替换快照之间不再让出执行权。
                async with self._checked(scope, writing=True, lock=True):
                    self._histories[scope] = _Snapshot(edit.history, edit.anchor)
                    if key is not None:
                        self._starts.setdefault(scope, {})[key] = len(original.messages)

    async def append(self, scope: ConversationScope, *messages: ChatMessage) -> History:
        """用于程序登记已发生的交互，如工具调用和分次到达的结果。此处不执行工具。"""
        if not messages:
            raise ContextError("请至少提供一条消息")
        async with self._edit(scope) as edit:
            edit.history = edit.history.extend(*messages)
        return edit.history

    async def clear(self, scope: ConversationScope) -> None:
        """只释放指定工作历史。M03 的调用凭证和 M02 的业务数据仍按各自规则保留。"""
        if not isinstance(scope, ConversationScope):
            raise ContextError("请明确指定要释放的会话范围")
        lock = self._locks.setdefault(scope, asyncio.Lock())
        async with lock:
            self._histories.pop(scope, None)
            self._starts.pop(scope, None)
