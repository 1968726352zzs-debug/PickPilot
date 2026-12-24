"""M02 持久任务服务。导入本包只注册模型，启动与停止 Worker 由应用入口控制。"""

from .contracts import LeaseLost, RetryableError, TaskLease, TaskSettings, TaskSpec
from .models import AttemptStatus, ResearchTask, TaskAttempt, TaskDependency, TaskStatus
from .queue import TaskQueue
from .transitions import assert_run_done_in, resume_run_in, stop_run_in
from .worker import Handler, TaskContext, Worker

__all__ = [
    "AttemptStatus",
    "Handler",
    "LeaseLost",
    "ResearchTask",
    "RetryableError",
    "TaskAttempt",
    "TaskContext",
    "TaskDependency",
    "TaskLease",
    "TaskQueue",
    "TaskSettings",
    "TaskSpec",
    "TaskStatus",
    "Worker",
    "assert_run_done_in",
    "resume_run_in",
    "stop_run_in",
]
