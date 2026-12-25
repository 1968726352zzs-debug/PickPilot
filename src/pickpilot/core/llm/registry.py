"""只登记当前适配器已支持的能力。具体选哪一个模型由项目配置决定。"""

from dataclasses import dataclass
from types import MappingProxyType

from pickpilot.core.config.schema import Effort
from pickpilot.core.exceptions import ConfigError


@dataclass(frozen=True, slots=True)
class Capabilities:
    vision: bool
    efforts: tuple[Effort, ...]
    max_output: int
    max_thinking_output: int
    # 旧的 qwen-plus 兼容请求仍用 max_tokens，新版模型使用包含思考的总上限。
    output_field: str
    # 供应商硬限制和本地预算分开。每次用路由最终选中的模型，包含切换后的备用模型。
    window: int
    max_input: int
    max_thinking_input: int
    # 仅登记已支持当前百炼断点协议的模型，不能把主模型的能力套用到备用模型。
    explicit_cache: bool = False

    def supports(self, *, vision: bool, effort: Effort, max_tokens: int) -> bool:
        limit = self.max_output if effort == "off" else self.max_thinking_output
        return (not vision or self.vision) and effort in self.efforts and max_tokens <= limit


# 百炼北京地域的兼容接口能力，见官方各模型页及 qwen-api-via-openai-chat-completions。
# 3.8 的 high 实际按 xhigh 处理，不把两档当作等价，以免静默改变推理开销。
_MODELS = MappingProxyType(
    {
        "qwen4-max": Capabilities(
            True,
            ("off", "low", "high", "xhigh"),
            131072,
            262144,
            "max_completion_tokens",
            window=1_000_000,
            max_input=991_808,
            max_thinking_input=983_616,
            explicit_cache=True,
        ),
        "qwen3.8-max": Capabilities(
            True,
            ("off", "low", "xhigh"),
            131072,
            131072,
            "max_completion_tokens",
            window=1_000_000,
            max_input=991_808,
            max_thinking_input=983_616,
        ),
        "qwen-plus": Capabilities(
            False,
            ("off",),
            32768,
            0,
            "max_tokens",
            window=1_000_000,
            max_input=997_952,
            max_thinking_input=0,
        ),
    }
)


def capabilities(model: str) -> Capabilities:
    # 拼错的名称属于配置错误，不能偷偷改用另一个供应商或模型。
    spec = _MODELS.get(model)
    if spec is None:
        raise ConfigError("模型未在百炼能力表中登记，请检查模型标识")
    return spec
