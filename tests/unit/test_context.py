"""只使用虚构资料。预算和计划都能在没有凭据、账本和网络的环境计算。"""

from shutil import copytree

import pytest
from pydantic import ValidationError

from pickpilot.core.config.loader import PROJECT_ROOT
from pickpilot.core.config.schema import ModelConfig
from pickpilot.core.exceptions import ContextError, ModelError, PromptError
from pickpilot.core.llm import ImageInput, ModelRequest, ModelRouter, PromptRegistry, estimate_text
from pickpilot.core.llm.batching import BatchPlanner
from pickpilot.core.llm.context import measure_context


@pytest.fixture
def model(config_snapshot):
    cfg = config_snapshot.config.model
    cfg.text = cfg.vision = "qwen4-max"
    cfg.role_overrides = {}
    cfg.routing.unavailable_models = []
    cfg.routing.tasks.review_analysis = "high"
    cfg.context_tokens = 65_536
    cfg.context.reserve_tokens = 256
    return cfg


def planner(model, rows, registry=None):
    route = ModelRouter(model).plan(ModelRequest(task_type="review_analysis"))
    data = {
        "product_name": "示例扫地机 A",
        "user_requirement": "短毛地毯的一遍清理效果",
        "product_claims": "一遍吸净",
        "reviews": rows,
    }
    return BatchPlanner(
        model,
        route,
        registry or PromptRegistry({"common": "v1", "context": "v1", "review_analysis": "v1"}),
        data,
        "reviews",
    )


def test_estimates_count_utf8_and_reject_invalid_input():
    assert estimate_text("") == 0
    assert estimate_text("A中🐱") == 8
    with pytest.raises(ContextError):
        estimate_text("PRIVATE\udfff")


@pytest.mark.parametrize(
    ("field", "value"),
    [("max_calls", 0), ("image_tokens", 0), ("reserve_tokens", -1), ("image_tokens", 1.5)],
)
def test_invalid_local_limits(model, field, value):
    data = model.model_dump()
    data["context"][field] = value
    with pytest.raises(ValidationError):
        ModelConfig.model_validate(data)


def test_selected_model_window_reserves_output_and_overhead(model):
    model.context_tokens = None
    model.routing.high.max_tokens = 262144
    route = ModelRouter(model).plan(ModelRequest(task_type="review_analysis"))
    usage = measure_context(model, route, "问题", "规则")
    assert usage.input_budget == 1_000_000 - 262144 - 256
    assert usage.estimated_input_tokens == 12
    # 换低输出上限后，控制输入的会是供应商的最大输入值。
    model.routing.high.max_tokens = 100
    model.fallback_order = ["qwen3.8-max"]
    model.routing.unavailable_models = ["qwen4-max"]
    model.routing.tasks.review_analysis = "xhigh"
    model.routing.xhigh.max_tokens = 100
    route = ModelRouter(model).plan(ModelRequest(task_type="review_analysis"))
    assert route.used_fallback
    assert measure_context(model, route, "a").input_budget == 983616 - 256
    model.context.reserve_tokens = 1_000_000
    with pytest.raises(ContextError, match="窗口"):
        measure_context(model, route, "问题")


def test_images_are_counted_per_frame_and_include_system(model):
    model.context_tokens = 210
    model.context.image_tokens = 100
    images = (ImageInput(b"\xff\xd8\xffsmall", "image/jpeg"),) * 2
    route = ModelRouter(model).plan(ModelRequest(images=images))
    value = measure_context(model, route, "1234", "说明")
    assert value.image_tokens == 200 and value.remaining == 0
    value.require_fit()
    with pytest.raises(ContextError):
        measure_context(model, route, "12345", "说明").require_fit()


def test_ten_thousand_records_fit_without_loss_or_sampling(model):
    # 包含 JSON、引号、换行及非 BMP 字符，检查按单项估算与模板最终编码完全一致。
    entries = [{"id": i, "text": '地毯🐱\n"毛发" <样例> & 残留'} for i in range(10_000)]
    job = planner(model, entries)
    plan = job.plan(())
    assert plan.minimum_calls == len(plan.groups) + 1 > 2
    assert [i for g in plan.groups for i in g] == list(range(len(entries)))
    assert not plan.omitted_indices
    assert all(size.input_budget == 65536 and size.remaining >= 0 for size in plan.usage)
    assert "残留" not in repr(plan)
    # 即使调用者在等待模型时改了原列表，后面的批次仍处理同一份数据。
    entries.clear()
    assert len(job.items) == 10000


def test_only_optional_rows_are_removed_and_original_order_is_preserved(model):
    model.context_tokens = 3100
    data = ["A", "B", "C" * 1100, "D" * 4000, "E", "F" * 1100, "G"]
    job = planner(model, data)
    with pytest.raises(ContextError, match="第 4 条"):
        job.plan(())
    plan = job.plan((0, 1, 3, 4, 6))
    assert plan.groups == ((0, 1, 2), (4, 5, 6))
    assert plan.omitted_indices == (3,)
    assert plan.minimum_calls == 3
    assert all(usage.remaining >= 0 for usage in plan.usage)


def test_optional_excess_does_not_make_paid_batches(model):
    model.context_tokens = 3000
    job = planner(model, ["必需", "Z" * 9000, "可选"])
    plan = job.plan((1, 2))
    assert plan.groups == ((0, 2),) and plan.omitted_indices == (1,)
    assert plan.minimum_calls == 1
    assert planner(model, ["一", "二"]).plan((0,)).omitted_indices == ()


@pytest.mark.parametrize("indices", [(0, 0), (2,), (-1,), (True,), [0], (0, 1)])
def test_bad_priority_indices_are_rejected(model, indices):
    with pytest.raises(ContextError):
        planner(model, ["一", "二"]).plan(indices)


@pytest.mark.parametrize("rows", [None, [], "误传单个文本", {"text": "一条"}])
def test_field_must_be_nonempty_list(model, rows):
    with pytest.raises(ContextError):
        planner(model, rows)


def test_no_silent_truncation_of_instructions_or_single_record(model):
    model.context_tokens = 100
    with pytest.raises(ContextError, match="固定"):
        planner(model, ["不重要"]).plan(())
    model.context_tokens = 3000
    with pytest.raises(ContextError) as caught:
        planner(model, ["PRIVATE" * 1000]).plan(())
    assert "PRIVATE" not in str(caught.value)


def test_bad_context_template_fails_during_local_plan(model, tmp_path):
    copytree(PROJECT_ROOT / "prompts", tmp_path / "prompts")
    versions = {"common": "v1", "review_analysis": "v1", "context": "v1"}
    model.context_tokens = 3000
    (tmp_path / "prompts/context/v1.md").write_text("{{ reviews }}", encoding="utf-8")
    job = planner(model, ["A" * 1100, "B" * 1100], PromptRegistry(versions, project_root=tmp_path))
    with pytest.raises(PromptError, match="上下文模板"):
        job.plan(())


def test_requirement_cannot_be_dropped_even_if_it_is_a_list(model):
    job = planner(model, ["样本"])
    data = job.fixed | {"reviews": ["样本"], "user_requirement": ["家里养猫", "预算上限 2000 元"]}
    with pytest.raises(ContextError, match="保留完整需求"):
        BatchPlanner(model, job.route, job.prompts, data, "user_requirement")


def test_window_too_small_for_any_merge_rejected_before_payment(model, tmp_path):
    # 模拟自定义的长汇总说明，让几条原始资料能各自装下，却连两条最短摘要都无法装下。
    copytree(PROJECT_ROOT / "prompts", tmp_path / "prompts")
    (tmp_path / "prompts/context/v1.md").write_text(
        "限制范围\n---\n压缩\n---\n" + "汇" * 200, encoding="utf-8"
    )
    prompts = PromptRegistry(
        {"common": "v1", "review_analysis": "v1", "context": "v1"}, project_root=tmp_path
    )
    job = planner(model, ["A" * 500, "B" * 500], prompts)
    empty = prompts.render("review_analysis", job.fixed)
    merge = prompts.contextualize(empty, field="reviews", stage="merge", sampled=False)
    model.context_tokens = (
        measure_context(model, job.route, merge.user, merge.system).estimated_input_tokens + 10
    )
    with pytest.raises(ContextError, match="最短摘要"):
        job.plan(())


def test_invalid_images_rejected_at_preview(model):
    model.routing.max_images = 1
    model.routing.max_image_bytes = 10
    frame = ImageInput(b"\xff\xd8\xffimage", "image/jpeg")
    for images in [
        (frame, frame),
        (ImageInput(b"bad", "image/jpeg"),),
        (ImageInput(b"\xff\xd8\xff" + "字".encode() * 4, "image/jpeg"),),
    ]:
        with pytest.raises(ModelError):
            ModelRouter(model).plan(ModelRequest(images=images))
