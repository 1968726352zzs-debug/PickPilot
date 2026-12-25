"""把业务任务、复杂度与冲突标记换算成一次调用的思考档位及资源上限。"""

from pickpilot.core.config.schema import Effort, ModelConfig, TaskEfforts
from pickpilot.core.exceptions import ConfigError, ModelError

from .contracts import ModelRequest

# 档位从低到高排列。允许调用者提出更高要求，但不能降低决策任务规定的最低档位。
_LEVELS: tuple[Effort, ...] = ("off", "low", "high", "xhigh")


def choose_effort(request: ModelRequest, task: str, tasks: TaskEfforts) -> Effort:
    if not isinstance(task, str) or task not in TaskEfforts.model_fields:
        raise ModelError("请使用 model.routing.tasks 中定义的任务类型")
    if type(request.evidence_conflict) is not bool:
        raise ModelError("证据冲突标记须为布尔值")
    levels: list[Effort] = [getattr(tasks, task)]
    if request.complexity is not None:
        if request.complexity not in _LEVELS:
            raise ModelError("任务复杂度不属于支持的思考档位")
        levels.append(request.complexity)
    if request.evidence_conflict:
        levels.append(tasks.evidence_conflict)
    return max(levels, key=_LEVELS.index)


def limits(config: ModelConfig, effort: Effort, *, vision: bool) -> tuple[int, float]:
    """视觉请求要给图片处理留出时间，避免低于同档位的文本推理时限。"""
    if effort == "off":
        tokens = config.max_tokens
        timeout = config.vision_timeout_seconds if vision else config.timeout_seconds
    else:
        profile = {
            "low": config.routing.low,
            "high": config.routing.high,
            "xhigh": config.routing.xhigh,
        }[effort]
        tokens, timeout = profile.max_tokens, profile.timeout_seconds
    if vision:
        if config.vision_timeout_seconds is None:
            raise ConfigError("请填写 model.vision_timeout_seconds")
        timeout = max(config.vision_timeout_seconds, timeout or 0)
    if tokens is None or timeout is None:
        raise ConfigError("请填写模型的输出上限和请求超时")
    return tokens, timeout
