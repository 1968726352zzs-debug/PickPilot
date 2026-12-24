"""仓储共用的归属检查和输入边界。事务由外层工作单元统一提交或回滚。"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic import ConfigDict, JsonValue, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pickpilot.core.database.base import Base
from pickpilot.core.exceptions import RepositoryError
from pickpilot.core.models import ResearchRun, RunStatus

WRITABLE = frozenset({RunStatus.RUNNING, RunStatus.PARTIAL})

# JSON 快照只接受可直接落库的结构。严格模式避免把数字键变成字符串后覆盖同名键。
_DOCUMENT = TypeAdapter(dict[str, JsonValue], config=ConfigDict(strict=True, allow_inf_nan=False))


def document(value: dict[str, Any]) -> dict[str, Any]:
    """重建所有嵌套容器，调用方继续修改自己的输入时不影响这次调研。"""
    try:
        return _DOCUMENT.validate_python(value)
    except ValidationError:
        # 校验器的默认错误会带上输入内容，不能直接回显用户资料。
        raise RepositoryError("请提供有效的 JSON 对象，数值须有限，时间和金额请明确格式") from None


def require_ids(*ids: UUID) -> None:
    if any(not isinstance(value, UUID) for value in ids):
        raise RepositoryError("记录编号必须为 UUID")


def text(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise RepositoryError("请填写有效的文本，不能留空或包含空字符")
    return value


def timestamp(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise RepositoryError("请提供带时区的时间")
    return value.astimezone(UTC)


class Repository:
    """同一工作单元内的仓储共享一个会话，不能在其中一个仓储内提前提交。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _save[T: Base](self, item: T) -> T:
        self.session.add(item)
        # 立即拿到数据库约束的反馈和新对象的编号，后续还可在本事务内引用它。
        await self.session.flush()
        return item

    async def _run(self, case_id: UUID, run_id: UUID, *, for_update: bool) -> ResearchRun:
        require_ids(case_id, run_id)
        query = select(ResearchRun).where(ResearchRun.case_id == case_id, ResearchRun.id == run_id)
        if for_update:
            query = query.with_for_update()
        # 等待锁期间另一个事务可能已停止调研，必须用数据库返回的状态刷新会话中的旧对象。
        run = await self.session.scalar(query.execution_options(populate_existing=True))
        if run is None:
            raise RepositoryError("当前选购中找不到这轮调研")
        return run

    async def _writable_run(self, case_id: UUID, run_id: UUID) -> ResearchRun:
        # 追加资料和完成调研都先锁运行行，禁止在已发布的历史版本上补写迟到的响应。
        run = await self._run(case_id, run_id, for_update=True)
        if run.status not in WRITABLE:
            raise RepositoryError("这轮调研已暂停、停止或结束，不能再追加资料")
        return run
