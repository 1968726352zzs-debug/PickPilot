"""本地规则路由。只做选择，不取凭据、不预留费用、不访问模型服务。"""

from pydantic import ValidationError

from pickpilot.core.config.schema import ModelConfig, valid_route_name
from pickpilot.core.exceptions import ConfigError, ModelError

from .contracts import ModelRequest, ModelRoute
from .messages import validate_images
from .policy import choose_effort, limits
from .registry import capabilities


class ModelRouter:
    def __init__(self, config: ModelConfig) -> None:
        # 内存构造的快照也需重新校验，尤其不能越过百炼域名限制。
        try:
            self.config = ModelConfig.model_validate(config.model_dump())
        except ValidationError:
            raise ConfigError("请核对 model 下的百炼地址、模型名称和路由参数") from None

    def plan(self, request: ModelRequest) -> ModelRoute:
        # 1. 以实际附件判断所需能力。带图的评论任务同时保留评论策略和视觉要求。
        if not isinstance(request, ModelRequest) or not isinstance(request.images, tuple):
            raise ModelError("模型请求和有序附件格式不正确")
        if request.expected_reuses is not None and (
            type(request.expected_reuses) is not int
            or request.expected_reuses < 0
            or request.expected_reuses >= 2**63
        ):
            raise ModelError("预计复用次数必须为非负整数")
        limits_config = self.config.routing
        validate_images(
            request.images,
            max_images=limits_config.max_images,
            max_image_bytes=limits_config.max_image_bytes,
            max_total_bytes=limits_config.max_total_bytes,
        )
        vision = bool(request.images)
        task = request.task_type
        if task is None:
            task = "image_analysis" if vision else "general"
        if not vision and task in ("image_analysis", "video_frames"):
            raise ModelError("图片分析或视频帧分析缺少附件")
        role = request.role
        if role is not None and (not isinstance(role, str) or not valid_route_name(role)):
            raise ModelError("专家角色须为简短的角色标识")

        # 2. 优先取角色指定的模型，没有指定时沿用当前输入类型的默认模型。
        config = self.config
        override = config.role_overrides.get(role) if role else None
        preferred = override or (config.vision if vision else config.text)
        if not preferred:
            raise ConfigError("请填写 model.vision" if vision else "请填写 model.text")
        reasons = ["角色指定" if override else "视觉默认" if vision else "文本默认"]

        # 3、4. 确定任务要求后再筛选候选，避免备用模型丢图、降低思考档位或截短输出。
        effort = choose_effort(request, task, config.routing.tasks)
        if request.evidence_conflict:
            reasons.append("证据冲突")
        if request.complexity is not None:
            reasons.append("指定复杂度 " + request.complexity)
        tokens, timeout = limits(config, effort, vision=vision)
        for name in dict.fromkeys((preferred, *config.fallback_order)):
            spec = capabilities(name)
            if name in config.routing.unavailable_models:
                reasons.append(name + " 已停用")
                continue
            if not spec.supports(vision=vision, effort=effort, max_tokens=tokens):
                reasons.append(name + " 能力或输出上限不匹配")
                continue
            # 只在发送前选择一次。网络异常后不在这里换模型重发，避免重复扣费。
            return ModelRoute(
                task_type=task,
                role=role,
                input_type="vision" if vision else "text",
                image_count=len(request.images),
                preferred_model=preferred,
                model=name,
                effort=effort,
                max_tokens=tokens,
                timeout_seconds=timeout,
                temperature=config.temperature,
                reason="，".join(reasons),
            )
        raise ConfigError("没有满足输入、思考和输出要求的可用模型，请检查模型与备用列表")
