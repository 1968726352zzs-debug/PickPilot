"""只在内存中修改配置副本，以项目的 YAML 结构为准，禁止访问系统凭据。"""

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from ruamel.yaml import YAML

from pickpilot.core.config import ConfigSnapshot
from pickpilot.core.config.schema import ContextConfig, PriceTier, ProjectConfig, PromptCacheConfig

_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config/config.yaml"


@pytest.fixture
def document() -> dict[str, Any]:
    # 每个用例从同一份只读文件解析自己的副本。避免用普通 dict 掩盖保留注释时的类型差异。
    reader = YAML(typ="rt")
    reader.preserve_quotes = True
    with _CONFIG_PATH.open(encoding="utf-8") as stream:
        return reader.load(stream)


def test_unset_does_not_mean_zero_false_or_empty(document: dict[str, Any]) -> None:
    document["runtime"]["port"] = None
    document["memory"]["enabled"] = False
    document["model"]["fallback_order"] = []
    document["agent"]["prompt_versions"] = {}
    document["budget"].update(max_cost_per_run=0, max_cost_per_call=0)

    config = ProjectConfig.model_validate(document)

    assert config.runtime.port is None
    assert config.memory.enabled is False
    assert config.model.fallback_order == []
    assert config.agent.prompt_versions == {}
    assert config.budget.max_cost_per_run == 0
    assert config.sources.analysis.requireEvidenceReferences is True


def test_omissions_typos_and_null_collections_have_distinct_errors(
    document: dict[str, Any],
) -> None:
    del document["storage"]
    del document["runtime"]["port"]
    document["sources"]["primary"]["commerce"]["use_for"] = []
    document["agent"]["mcp_services"] = None

    with pytest.raises(ValidationError) as caught:
        ProjectConfig.model_validate(document)

    errors = {error["loc"]: error["type"] for error in caught.value.errors(include_input=False)}
    assert errors == {
        ("storage",): "missing",
        ("runtime", "port"): "missing",
        ("sources", "primary", "commerce", "use_for"): "extra_forbidden",
        ("agent", "mcp_services"): "list_type",
    }


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("runtime", "port", 0),
        ("runtime", "port", 65536),
        ("runtime", "port", "8080"),
        ("runtime", "max_retries", True),
        ("model", "text", "   "),
        ("model", "max_tokens", 1.5),
        ("model", "temperature", float("nan")),
        ("model", "role_overrides", {"": "model"}),
        ("agent", "max_depth", -1),
        ("agent", "max_iterations", 0),
        ("agent", "mcp_services", [""]),
        ("research", "provider_concurrency", {"test": 0}),
        ("research", "frame_interval_seconds", 0),
        ("research", "max_videos", -1),
        ("rag", "rrf_constant", 0),
        ("memory", "enabled", "false"),
        ("budget", "max_cost_per_run", -1),
        ("budget", "max_cost_per_call", float("inf")),
        ("logging", "module_levels", {"worker": "unknown"}),
        ("logging", "external_tracing", 1),
        ("storage", "db_pool_size", 0),
    ],
)
def test_reject_wrong_types_and_ranges(
    document: dict[str, Any], section: str, field: str, value: object
) -> None:
    document[section][field] = value
    with pytest.raises(ValidationError) as caught:
        ProjectConfig.model_validate(document)
    assert caught.value.errors(include_input=False)[0]["loc"][:2] == (section, field)


def test_annotated_yaml_scalars_keep_their_meaning(document: dict[str, Any]) -> None:
    reader = YAML(typ="rt")
    reader.preserve_quotes = True
    values = reader.load('flag: &enabled true\ncopy: *enabled\nname: "model"\ntimeout: 0.25\n')
    document["memory"]["enabled"] = values["copy"]
    document["model"].update(text=values["name"], timeout_seconds=values["timeout"])
    document["runtime"].update(port=65535, max_retries=0)
    document["rag"].update(chunk_size=1, chunk_overlap=0)

    config = ProjectConfig.model_validate(document)
    assert config.memory.enabled is True
    assert config.model.text == "model"
    assert config.model.timeout_seconds == 0.25
    assert config.runtime.port == 65535

    # 带锚点的布尔值在 ruamel.yaml 中继承 int，也不能将其读为数字。
    document["research"]["provider_concurrency"] = {"test": values["flag"]}
    with pytest.raises(ValidationError) as caught:
        ProjectConfig.model_validate(document)
    assert caught.value.errors(include_input=False)[0]["loc"] == (
        "research",
        "provider_concurrency",
        "test",
    )


@pytest.mark.parametrize(
    ("section", "limit", "field", "bound", "invalid"),
    [
        ("agent", "timeout_seconds", "tool_timeout_seconds", 1, 2),
        ("research", "max_reviews", "frequent_issue_threshold", 2, 3),
        ("rag", "chunk_size", "chunk_overlap", 4, 4),
        ("rag", "chunk_size", "chunk_overlap", 4, 5),
        ("budget", "max_cost_per_run", "max_cost_per_call", 0, 0.01),
        ("logging", "rotation_mb", "max_total_mb", 2, 1),
    ],
)
def test_cross_field_rules_wait_for_both_values(
    document: dict[str, Any], section: str, limit: str, field: str, bound: int, invalid: float
) -> None:
    # 一项尚未定值时保留另一项的原值，不推断缺失侧。定值后错误落在具体字段上。
    document[section][limit] = None
    document[section][field] = invalid
    ProjectConfig.model_validate(document)
    document[section][limit] = bound
    with pytest.raises(ValidationError) as caught:
        ProjectConfig.model_validate(document)
    error = caught.value.errors(include_input=False)[0]
    assert error["loc"] == (section, field)
    assert error["type"] == "config_rule"


@pytest.mark.parametrize(
    "condition",
    [
        "product_variant_confirmed",
        "primary_evidence_checked",
        "decision_relevant_gap",
        "no_reusable_answer",
        "access_allowed",
        "cost_authorized",
    ],
)
def test_supplement_needs_every_condition(document: dict[str, Any], condition: str) -> None:
    rules = document["sources"]["supplement"]["requireAll"]
    rules.remove(condition)
    rules.append(rules[0])  # 保持长度不变，看是否真正检查了缺少哪项条件。
    with pytest.raises(ValidationError) as caught:
        ProjectConfig.model_validate(document)
    error = caught.value.errors(include_input=False)[0]
    assert error["loc"] == ("sources", "supplement", "requireAll")
    assert condition in error["msg"]


@pytest.mark.parametrize(
    ("source", "field", "value"),
    [
        ("supplement", "mode", "always"),
        ("supplement", "onFailure", "discard"),
        ("analysis", "requireEvidenceReferences", False),
        ("analysis", "requireEvidenceReferences", 1),
        ("analysis", "requireEvidenceReferences", "true"),
    ],
)
def test_source_policy_cannot_be_weakened(
    document: dict[str, Any], source: str, field: str, value: object
) -> None:
    document["sources"][source][field] = value
    with pytest.raises(ValidationError) as caught:
        ProjectConfig.model_validate(document)
    assert caught.value.errors(include_input=False)[0]["loc"] == ("sources", source, field)


def test_slash_separated_credential_name_is_kept(document: dict[str, Any]) -> None:
    alias = "PickPilot/测试/Bailian/ApiKey"
    document["credential_refs"]["bailian"] = alias
    config = ProjectConfig.model_validate(document)
    assert config.credential_refs.bailian == alias
    assert alias not in repr(config)
    assert alias not in repr(config.credential_refs)


@pytest.mark.parametrize(
    "synthetic",
    [
        "postgresql://user:fake-value@localhost/db",
        "host=localhost password=fake-value",
        "password: fake-value",
        "Bearer fake-value",
        "sk-fake-value",
        "ei_" + "example123" * 4,
        "xm_live_" + "example123" * 3,
        "0123abcd" * 4,
        "0123abcd" * 8,
        "alias\x00suffix",
    ],
)
def test_credential_error_hides_input(document: dict[str, Any], synthetic: str) -> None:
    document["credential_refs"]["database"] = synthetic
    with pytest.raises(ValidationError) as caught:
        ProjectConfig.model_validate(document)
    assert synthetic not in str(caught.value)
    assert "fake-value" not in str(caught.value)
    error = caught.value.errors(include_input=False, include_context=False)[0]
    assert error["loc"] == ("credential_refs", "database")
    assert "凭据别名" in error["msg"]
    assert synthetic not in error["msg"]
    assert "fake-value" not in error["msg"]


@pytest.mark.parametrize(
    "host", ["llm-sample.cn-beijing.maas.aliyuncs.com", "dashscope.aliyuncs.com"]
)
def test_bailian_url_is_validated_but_not_exposed(document: dict[str, Any], host: str) -> None:
    document["model"].update(base_url=f"https://{host}/compatible-mode/v1", text="qwen-plus")
    config = ProjectConfig.model_validate(document)
    assert config.model.base_url == document["model"]["base_url"]
    assert host not in repr(config)
    # 归档保留复盘需要的模型名，业务空间地址和凭据名称均不导出。
    archive = ConfigSnapshot(1, config).redacted()["config"]
    assert "base_url" not in archive["model"] and "credential_refs" not in archive
    assert archive["model"]["text"] == "qwen-plus"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("base_url", "http://dashscope.aliyuncs.com/compatible-mode/v1"),
        ("base_url", "https://dashscope.aliyuncs.com.example.org/compatible-mode/v1"),
        ("base_url", "https://fake@dashscope.aliyuncs.com/compatible-mode/v1"),
        ("base_url", "https://dashscope.aliyuncs.com/compatible-mode/v1?key=FAKE"),
        ("base_url", "https://llm-demo.cn-beijing.maas.aliyuncs.com/api/v1"),
        ("base_url", "https://a.b.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"),
        ("base_url", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"),
        ("temperature", -0.01),
        ("temperature", 2.0),
        ("text", "qwen plus"),
        ("text", "sk-fixture"),
        ("text", "https://example.invalid"),
    ],
)
def test_bad_bailian_config_fails_without_echoing_input(
    document: dict[str, Any], key: str, value: str | float
) -> None:
    document["model"][key] = value
    with pytest.raises(ValidationError) as error:
        ProjectConfig.model_validate(document)
    assert ("model", key) in [item["loc"] for item in error.value.errors()]
    assert str(value) not in str(error.value)


@pytest.mark.parametrize(
    "values",
    [
        {"target_ratio": 0},
        {"target_ratio": True},
        {"target_ratio": float("nan")},
        {"target_ratio": 0.8},  # 仍须小于缺省压力阈值。
        {"target_ratio": 0.7, "pressure_ratio": 0.5},
        {"pressure_ratio": 0.6},
        {"pressure_ratio": 1},
        {"pressure_ratio": "0.9"},
        {"recent_tokens": -1},
        {"recent_tokens": False},
        {"recent_tokens": 1.5},
    ],
)
def test_context_budget_rejects_invalid_limits(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ContextConfig.model_validate(
            {"reserve_tokens": 0, "image_tokens": 1, "max_calls": 1, **values}
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"up_to": True},
        {"up_to": 0},
        {"up_to": 100},  # 与前一档重复。
        {"up_to": 99},
        {"input_per_million": False},
        {"input_per_million": 0},
        {"input_per_million": float("inf")},
        {"input_per_million": 0.5},  # 正数，但低于前一档。
        {"output_per_million": True},
        {"output_per_million": float("nan")},
        {"output_per_million": -1},
        {"output_per_million": 1},
        {"unknown_cost": 0.3},
    ],
)
def test_price_tiers_require_ordered_limits_and_valid_rates(changes: dict[str, object]) -> None:
    # 使用虚构的单价，分别检查两列，任意一列回落都可能低估费用上界。
    first = {"up_to": 100, "input_per_million": 1, "output_per_million": 2}
    prices = {"model.1": [first, {**first, "up_to": 200, **changes}]}
    with pytest.raises(ValidationError, match="prices"):
        ContextConfig(reserve_tokens=0, image_tokens=1, max_calls=1, prices=prices)


@pytest.mark.parametrize(
    "prices", [None, {"model.1": []}, {"model.1": [{"up_to": 10}]}, {"sk-fixture": [{}]}]
)
def test_price_table_rejects_invalid_models_or_missing_rates(prices: object) -> None:
    with pytest.raises(ValidationError, match="prices") as caught:
        ContextConfig.model_validate(
            {"reserve_tokens": 0, "image_tokens": 1, "max_calls": 1, "prices": prices}
        )
    assert "sk-fixture" not in str(caught.value)


def test_prompt_cache_policy_defaults_and_minimum_values() -> None:
    assert PromptCacheConfig().model_dump() == {
        "mode": "auto",
        "ttl": "5m",
        "min_prefix_tokens": 1024,
        "min_reuses": 1,
        "wait_seconds": 3,
        "max_entries": 128,
    }
    policy = PromptCacheConfig(mode="explicit", ttl="1h", wait_seconds=0, max_entries=1)
    assert policy.wait_seconds == 0


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("mode", "force"),
        ("ttl", "10m"),
        ("min_prefix_tokens", 1023),
        ("min_prefix_tokens", "1024"),
        ("min_reuses", 0),
        ("min_reuses", True),
        ("wait_seconds", float("inf")),
        ("wait_seconds", float("nan")),
        ("wait_seconds", -0.5),
        ("wait_seconds", False),
        ("max_entries", 0),
        ("max_entries", 1.5),
    ],
)
def test_prompt_cache_policy_rejects_bad_values(key: str, value: object) -> None:
    with pytest.raises(ValidationError, match=key):
        PromptCacheConfig.model_validate({key: value})


@pytest.mark.parametrize(
    "rate",
    [
        "implicit_read_per_million",
        "cache_read_per_million",
        "cache_write_5m_per_million",
        "cache_write_1h_per_million",
    ],
)
def test_optional_cache_rates_are_independent_and_monotone_across_gaps(rate: str) -> None:
    # 合成价表的中间档缺价。它既不能继承前一档单价，也不能让后一档绕过递增检查。
    first = {"up_to": 100, "input_per_million": 1, "output_per_million": 2, rate: 0.5}
    tiers = [first, {**first, "up_to": 200, rate: None}, {**first, "up_to": 300}]
    values = {
        "reserve_tokens": 0,
        "image_tokens": 1,
        "max_calls": 1,
        "prices": {"model.1": tiers, "model.2": [{**first, rate: 0.1}]},
    }
    prices = ContextConfig.model_validate(values).prices
    assert [getattr(tier, rate) for tier in prices["model.1"]] == [0.5, None, 0.5]
    assert getattr(prices["model.2"][0], rate) == 0.1
    for invalid in (0.49, 0, -1, True, float("inf"), float("nan"), "1"):
        tiers[2][rate] = invalid
        with pytest.raises(ValidationError, match=rate):
            ContextConfig.model_validate(values)


def test_only_implicit_rate_must_fit_the_standard_input_reserve() -> None:
    # 隐式读取可以与普通输入同价，显式读写则允许高于普通输入价。
    tier = PriceTier(
        up_to=100,
        input_per_million=1,
        output_per_million=2,
        implicit_read_per_million=1,
        cache_read_per_million=1.1,
        cache_write_5m_per_million=1.2,
        cache_write_1h_per_million=2.4,
    )
    with pytest.raises(ValidationError, match="implicit_read_per_million.*"):
        PriceTier.model_validate({**tier.model_dump(), "implicit_read_per_million": 1.01})
