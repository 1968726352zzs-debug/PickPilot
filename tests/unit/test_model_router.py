"""验证四步路由的业务结果，所有输入都留在内存，不需要百炼凭据。"""

import pytest
from pydantic import ValidationError

from pickpilot.core.config.schema import ModelConfig
from pickpilot.core.exceptions import ConfigError, ModelError
from pickpilot.core.llm import ImageInput, ModelRequest, ModelRouter

FRAME = ImageInput(b"\xff\xd8\xffpixel", "image/jpeg")


@pytest.fixture
def model(config_snapshot):
    cfg = config_snapshot.config.model
    cfg.text = cfg.vision = "qwen4-max"
    cfg.role_overrides = {}
    cfg.fallback_order = []
    cfg.routing.unavailable_models = []
    cfg.routing.tasks.review_analysis = "high"
    cfg.routing.tasks.evidence_conflict = "xhigh"
    cfg.routing.tasks.image_analysis = "low"
    return cfg


def test_review_with_images_preserves_task_and_complexity(model):
    model.text = "qwen-plus"
    model.routing.high.max_tokens = 5000
    model.routing.high.timeout_seconds = 110
    model.vision_timeout_seconds = 150
    plan = ModelRouter(model).plan(
        ModelRequest(task_type="review_analysis", complexity="low", images=(FRAME,))
    )
    assert plan.task_type == "review_analysis" and plan.input_type == "vision"
    assert plan.model == "qwen4-max" and plan.effort == "high"
    assert (plan.max_tokens, plan.timeout_seconds) == (5000, 150)
    assert not plan.used_fallback


def test_conflict_and_complexity_raise_the_minimum(model):
    model.routing.tasks.product_extraction = "off"
    router = ModelRouter(model)
    task = "product_extraction"
    assert router.plan(ModelRequest(task_type=task)).effort == "off"
    assert router.plan(ModelRequest(task_type=task, complexity="high")).effort == "high"
    assert router.plan(ModelRequest(task_type=task, evidence_conflict=True)).effort == "xhigh"
    assert router.plan(ModelRequest(images=(FRAME,))).task_type == "image_analysis"


def test_role_and_ordered_fallback(model):
    model.role_overrides = {"专家": "qwen3.8-max"}
    request = ModelRequest(images=(FRAME,), role="专家")
    assert ModelRouter(model).plan(request).model == "qwen3.8-max"
    model.routing.unavailable_models = ["qwen3.8-max"]
    with pytest.raises(ConfigError, match="没有满足"):
        ModelRouter(model).plan(request)
    model.fallback_order = ["qwen-plus", "qwen4-max"]
    plan = ModelRouter(model).plan(request)
    assert plan.used_fallback and plan.preferred_model == "qwen3.8-max"
    assert plan.model == "qwen4-max" and "已停用" in plan.reason


def test_no_silent_downgrade_or_model_typo(model):
    model.text = "qwen-plus"
    with pytest.raises(ConfigError, match="没有满足"):
        ModelRouter(model).plan(ModelRequest(task_type="review_analysis"))
    model.text = "qwen-fake"
    model.fallback_order = ["qwen4-max"]
    with pytest.raises(ConfigError, match="未在"):
        ModelRouter(model).plan(ModelRequest())


def test_model_output_limit_checked_before_call(model):
    model.routing.high.max_tokens = 262144
    request = ModelRequest(task_type="review_analysis")
    assert ModelRouter(model).plan(request).max_tokens == 262144
    model.routing.high.max_tokens += 1
    with pytest.raises(ConfigError):
        ModelRouter(model).plan(request)


@pytest.mark.parametrize(
    "changes",
    [
        {"role": "sk-sample"},
        {"task_type": "__dict__"},
        {"task_type": "video_frames"},
        {"task_type": "image_analysis"},
        {"complexity": "max"},
        {"evidence_conflict": 1},
        {"images": ("https://example.invalid",)},
    ],
)
def test_invalid_routing_signals(model, changes):
    with pytest.raises(ModelError):
        ModelRouter(model).plan(ModelRequest(**changes))


@pytest.mark.parametrize(
    "patch",
    [
        {"vision": "sk-example"},
        {"fallback_order": ["qwen4-max", "qwen4-max"]},
        {"role_overrides": {"reviewer": "sk-fake"}},
        {"role_overrides": {"sk-fake": "qwen4-max"}},
    ],
)
def test_sensitive_or_duplicate_configuration(model, patch):
    with pytest.raises(ValidationError) as error:
        ModelConfig.model_validate(model.model_dump() | patch)
    assert "sk-" not in str(error.value)
