"""业务方描述任务和附件，路由器返回一次调用的确定参数。"""

from dataclasses import dataclass, field
from typing import Literal

from pickpilot.core.config.schema import Effort

from .messages import ImageInput


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """角色是程序指定的标识。复杂度只可提高基础档位，附件顺序与原始证据一致。"""

    task_type: str | None = None
    role: str | None = None
    complexity: Effort | None = None
    evidence_conflict: bool = False
    images: tuple[ImageInput, ...] = field(default=(), repr=False)
    # 业务计划在本次有效期内还会用几次同一前缀，不含本次。None 时根据本轮历史估计。
    expected_reuses: int | None = None


@dataclass(frozen=True, slots=True)
class ModelRoute:
    """不携带密钥、原始消息、文件或图片地址，可供上层在调用前检查模型与用量上限。"""

    task_type: str
    role: str | None
    input_type: Literal["text", "vision"]
    image_count: int
    preferred_model: str
    model: str
    effort: Effort
    max_tokens: int
    timeout_seconds: float
    temperature: float | None
    reason: str

    @property
    def used_fallback(self) -> bool:
        return self.preferred_model != self.model
