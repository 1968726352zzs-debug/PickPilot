"""入队参数、不可复用的租约和执行策略。与 ORM 分开，避免在长任务中持有数据库会话。"""

import math
from dataclasses import KW_ONLY, dataclass
from datetime import datetime, timedelta
from uuid import UUID

from pickpilot.core.exceptions import TaskError


class LeaseLost(TaskError):
    """工作进程已无权执行或回写，必须放弃手里的结果。"""


class RetryableError(Exception):
    """处理器明确判断为短暂故障。即使抛出此异常，仍须通过队列的重试安全检查。"""


@dataclass(frozen=True)
class TaskSettings:
    """所有参数由同一份已校验配置注入，启动时拒绝缺值或互相矛盾的策略。"""

    worker_concurrency: int
    media_concurrency: int
    lease_seconds: float
    max_retries: int
    heartbeat_seconds: float
    poll_seconds: float
    task_timeout_seconds: float
    retry_base_seconds: float
    retry_max_seconds: float
    priority_aging_seconds: float

    def __post_init__(self) -> None:
        counts = self.worker_concurrency, self.media_concurrency, self.max_retries
        if any(type(n) is not int for n in counts) or min(counts[:2]) < 1 or self.max_retries < 0:
            raise TaskError("任务并发量应为正整数，最大重试次数应为非负整数")
        for value in (
            self.lease_seconds,
            self.heartbeat_seconds,
            self.poll_seconds,
            self.task_timeout_seconds,
            self.retry_base_seconds,
            self.retry_max_seconds,
            self.priority_aging_seconds,
        ):
            if (
                type(value) not in (float, int)
                or not math.isfinite(value)
                or value < timedelta.resolution.total_seconds()
            ):
                raise TaskError("任务时间参数必须是正数，精度为微秒")
        if self.heartbeat_seconds >= self.lease_seconds:
            raise TaskError("心跳间隔必须短于租约")
        if self.retry_max_seconds < self.retry_base_seconds:
            raise TaskError("重试间隔上限必须大于或等于初始间隔")


def require_text(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise TaskError("任务标识或引用无效")


@dataclass(frozen=True)
class TaskSpec:
    """同一运行中的幂等键只绑定一份任务描述。显式声明可重试后才允许自动重放。"""

    run_id: UUID
    kind: str
    idempotency_key: str
    _: KW_ONLY
    priority: int = 0
    parent_task_id: UUID | None = None
    dependencies: tuple[UUID, ...] = ()
    input_ref: str | None = None
    retry_safe: bool = False
    media: bool = False
    paid: bool = False

    def __post_init__(self) -> None:
        require_text(self.kind)
        require_text(self.idempotency_key)
        if self.input_ref is not None:
            require_text(self.input_ref)
        if type(self.priority) is not int or not -(2**31) <= self.priority < 2**31:
            raise TaskError("任务优先级必须为数据库可存储的 32 位整数")
        if any(type(flag) is not bool for flag in (self.media, self.paid, self.retry_safe)):
            raise TaskError("任务类型、费用与重试开关必须为布尔值")
        if not isinstance(self.run_id, UUID) or (
            self.parent_task_id is not None and not isinstance(self.parent_task_id, UUID)
        ):
            raise TaskError("运行与父任务标识必须为 UUID")
        if not isinstance(self.dependencies, tuple) or any(
            not isinstance(k, UUID) for k in self.dependencies
        ):
            raise TaskError("依赖必须为任务编号组成的元组")
        if len(self.dependencies) != len(set(self.dependencies)):
            raise TaskError("同一条任务依赖不可重复添加")


@dataclass(frozen=True)
class TaskLease:
    """执行器只接收本次尝试的必要信息。截止时间固定，心跳不能延长单次执行上限。"""

    task_id: UUID
    attempt_id: UUID
    run_id: UUID
    worker_id: str
    kind: str
    input_ref: str | None
    paid: bool
    deadline_at: datetime
