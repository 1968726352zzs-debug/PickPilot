"""定义 config/config.yaml 的结构与业务约束，不负责读文件、访问凭据或发起请求。

Pydantic v2 中，写成「类型 | None」且不提供默认值，表示键必须出现，但值可为 null。
这样能区分漏写字段和暂未定值，也不会把 null 自动变成 0、空列表或已获授权。
"""

import logging
import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveFloat,
    PositiveInt,
    ValidationInfo,
    field_validator,
)
from pydantic_core import PydanticCustomError
from ruamel.yaml.scalarbool import ScalarBoolean


class _ConfigSection(BaseModel):
    """所有层级共用的校验规则，避免只在根节点拦截拼错的键。"""

    # 不把字符串 "0"、"false" 当作数字或布尔值。非有限数也不能用来绕过上限。
    # 打印异常时隐藏输入，调用方提取结构化错误时仍需显式关闭 include_input。
    model_config = ConfigDict(
        strict=True, extra="forbid", allow_inf_nan=False, hide_input_in_errors=True
    )


def _yaml_scalar(value: object) -> object:
    # ruamel.yaml 为了保留锚点，会把 &flag true 读成 int 子类 ScalarBoolean。
    # 还原其布尔语义后再做严格校验，既能当开关，也不会被误当成次数或费用。
    if isinstance(value, ScalarBoolean):
        return bool(value)
    return value


# 字段复用同一套单位边界。保留原字符串，避免悄悄改动路径和凭据名称。
Text = Annotated[str, Field(pattern=r"\S")]
Flag = Annotated[bool, BeforeValidator(_yaml_scalar)]
Count = Annotated[PositiveInt, BeforeValidator(_yaml_scalar)]
ZeroOrMore = Annotated[NonNegativeInt, BeforeValidator(_yaml_scalar)]
PositiveNumber = Annotated[PositiveFloat, BeforeValidator(_yaml_scalar)]
NonNegativeNumber = Annotated[NonNegativeFloat, BeforeValidator(_yaml_scalar)]
Number = Annotated[float, BeforeValidator(_yaml_scalar)]


class RuntimeConfig(_ConfigSection):
    host: Text | None
    port: Annotated[Count, Field(le=65535)] | None
    worker_concurrency: Count | None
    media_concurrency: Count | None
    lease_seconds: PositiveNumber | None
    max_retries: ZeroOrMore | None
    cache_ttl_seconds: NonNegativeNumber | None
    heartbeat_seconds: PositiveNumber | None
    poll_seconds: PositiveNumber | None
    task_timeout_seconds: PositiveNumber | None
    retry_base_seconds: PositiveNumber | None
    retry_max_seconds: PositiveNumber | None
    priority_aging_seconds: PositiveNumber | None

    @field_validator("heartbeat_seconds")
    @classmethod
    def heartbeat_before_expiry(cls, value: float | None, info: ValidationInfo) -> float | None:
        # 心跳必须在租约到期之前续上，否则仍在处理的任务可能被其他执行器接管。
        lease = info.data.get("lease_seconds")
        if value is not None and lease is not None and value >= lease:
            raise PydanticCustomError("config_rule", "心跳间隔必须小于 runtime.lease_seconds")
        return value

    @field_validator("retry_max_seconds")
    @classmethod
    def retry_window(cls, value: float | None, info: ValidationInfo) -> float | None:
        base = info.data.get("retry_base_seconds")
        if value is not None and base is not None and value < base:
            raise PydanticCustomError("config_rule", "退避上限不能小于 runtime.retry_base_seconds")
        return value


class ModelConfig(_ConfigSection):
    text: Text | None
    vision: Text | None
    speech: Text | None
    role_overrides: dict[Text, Text]
    fallback_order: list[Text]
    # 不同模型的温度范围不同，未选择实际模型时只能校验数值类型和有限性。
    temperature: Number | None
    max_tokens: Count | None
    context_tokens: Count | None
    timeout_seconds: PositiveNumber | None
    vision_timeout_seconds: PositiveNumber | None


class AgentConfig(_ConfigSection):
    max_iterations: Count | None
    max_concurrency: Count | None
    max_depth: ZeroOrMore | None
    max_tasks: Count | None
    timeout_seconds: PositiveNumber | None
    prompt_versions: dict[Text, Text]
    skill_versions: dict[Text, Text]
    tool_timeout_seconds: PositiveNumber | None
    output_repair_attempts: ZeroOrMore | None
    mcp_services: list[Text]

    @field_validator("tool_timeout_seconds")
    @classmethod
    def check_tool_timeout(cls, value: float | None, info: ValidationInfo) -> float | None:
        # info.data 只包含排在当前字段之前且已通过校验的值。两项都定值才比较。
        total = info.data.get("timeout_seconds")
        if total is not None and value is not None and value > total:
            raise PydanticCustomError("config_rule", "单次工具超时不能超过整次调研时限")
        return value


# 来源分工见 PRD F11。字段沿用 YAML 的大小写，错误路径和设置页可直接对照原文件。
class PlatformSource(_ConfigSection):
    platforms: Annotated[list[Text], Field(min_length=1)]
    useFor: Annotated[list[Text], Field(min_length=1)]


class PrimarySource(_ConfigSection):
    provider: Literal["EveryInfra"]
    commerce: PlatformSource
    content: PlatformSource


class ComparisonSource(_ConfigSection):
    provider: Literal["Haina"]
    useFor: Annotated[list[Text], Field(min_length=1)]


class SupplementPlatforms(_ConfigSection):
    comparative_test_article: Literal["zhihu"]
    test_footage_or_teardown: Literal["bilibili"]


# 配置可以增加条件，但不能放宽补查的最低门槛。这里仅验证规则是否完整；
# 真正执行查询前，还需按当时的证据、访问许可与费用授权逐项判断。
_REQUIRED_CONDITIONS = frozenset(
    {
        "product_variant_confirmed",
        "primary_evidence_checked",
        "decision_relevant_gap",
        "no_reusable_answer",
        "access_allowed",
        "cost_authorized",
    }
)


class SupplementSource(_ConfigSection):
    provider: Literal["Xmedi"]
    mode: Literal["on_demand"]
    requireAll: list[Text]
    platformByNeed: SupplementPlatforms
    onFailure: Literal["preserve_evidence_and_mark_gap"]

    @field_validator("requireAll")
    @classmethod
    def check_conditions(cls, value: list[str]) -> list[str]:
        # 用集合判断包含关系，避免用重复项凑够数量。返回原列表，保留配置顺序。
        missing = _REQUIRED_CONDITIONS.difference(value)
        if missing:
            # 只输出代码中已知的规则名，绝不拼接文件中输入的未知值。
            raise PydanticCustomError(
                "config_rule", "缺少必要补查条件 " + "、".join(sorted(missing))
            )
        return value


class AnalysisSource(_ConfigSection):
    provider: Literal["Bailian"]
    useFor: Annotated[list[Text], Field(min_length=1)]
    requireEvidenceReferences: Flag

    @field_validator("requireEvidenceReferences")
    @classmethod
    def require_evidence(cls, value: bool) -> bool:
        # 先校验严格布尔类型，再检查真值，避免数字 1 冒充明确开启的证据要求。
        if not value:
            raise PydanticCustomError("config_rule", "决定性结论必须引用证据，此项须为 true")
        return value


class SourcesConfig(_ConfigSection):
    primary: PrimarySource
    comparison: ComparisonSource
    supplement: SupplementSource
    analysis: AnalysisSource


class ResearchConfig(_ConfigSection):
    mode: Literal["快速对比", "深度调研"] | None
    timeout: PositiveNumber | None
    provider_concurrency: dict[Text, Count]
    max_candidates: Count | None
    max_reviews: Count | None
    review_window_days: Count | None
    # 相似度的量纲由实际算法决定，不预设算法相关的阈值范围。
    similarity_threshold: Number | None
    frequent_issue_threshold: Count | None
    max_videos: ZeroOrMore | None
    max_video_seconds: PositiveNumber | None
    ocr_engine: Text | None
    frame_interval_seconds: PositiveNumber | None
    event_window_seconds: NonNegativeNumber | None
    price_ttl_seconds: NonNegativeNumber | None
    max_supplement_calls: ZeroOrMore | None

    @field_validator("frequent_issue_threshold")
    @classmethod
    def check_review_threshold(cls, value: int | None, info: ValidationInfo) -> int | None:
        # 当触发阈值超过每款商品的总取样上限时，即使所有评价都有效也无法触发。
        limit = info.data.get("max_reviews")
        if limit is not None and value is not None and value > limit:
            raise PydanticCustomError("config_rule", "高频问题的触发条数不能超过评价采样上限")
        return value


class RagConfig(_ConfigSection):
    embedding_model: Text | None
    rerank_model: Text | None
    chunk_size: Count | None
    chunk_overlap: ZeroOrMore | None
    top_k: Count | None
    keyword_candidates: Count | None
    vector_candidates: Count | None
    rrf_constant: PositiveNumber | None
    max_rewrites: ZeroOrMore | None

    @field_validator("chunk_overlap")
    @classmethod
    def check_overlap(cls, value: int | None, info: ValidationInfo) -> int | None:
        # 下一片的起点每次前进 chunk_size - chunk_overlap 个字符，步长必须大于零。
        size = info.data.get("chunk_size")
        if size is not None and value is not None and value >= size:
            raise PydanticCustomError("config_rule", "重叠字符数必须小于 rag.chunk_size")
        return value


class MemoryConfig(_ConfigSection):
    enabled: Flag | None
    retention_days: Count | None


class BudgetConfig(_ConfigSection):
    currency: Text | None
    max_cost_per_run: NonNegativeNumber | None
    max_cost_per_call: NonNegativeNumber | None
    pricing_version: Text | None
    exchange_rate_source: Text | None

    @field_validator("max_cost_per_call")
    @classmethod
    def check_call_cost(cls, value: float | None, info: ValidationInfo) -> float | None:
        # 0 是有效的免费上限，不能用 if limit 跳过。即使限额大于 0 也不代表授权。
        limit = info.data.get("max_cost_per_run")
        if limit is not None and value is not None and value > limit:
            raise PydanticCustomError("config_rule", "单次调用费用上限不能超过每轮费用上限")
        return value


def _check_log_level(value: str) -> str:
    # 与当前 Python 日志系统支持的级别保持一致，普通级别与模块覆盖使用相同规则。
    if value not in logging.getLevelNamesMapping():
        raise PydanticCustomError("config_rule", "日志级别须为已注册的 Python 日志级别")
    return value


LogLevel = Annotated[Text, AfterValidator(_check_log_level)]


class LoggingConfig(_ConfigSection):
    level: LogLevel | None
    console: Flag
    buffer_size: Count
    lock_timeout_seconds: PositiveNumber
    module_levels: dict[Text, LogLevel]
    retention_days: Count | None
    rotation_mb: PositiveNumber | None
    max_total_mb: PositiveNumber | None
    trace_retention_days: Count | None
    trace_max_mb: PositiveNumber
    diagnostic_body_scope: Literal["off", "model", "tool", "both"] | None
    diagnostic_max_mb: PositiveNumber
    diagnostic_body_bytes: Count
    export_max_mb: PositiveNumber
    diagnostic_retention_days: Count | None
    export_retention_days: Count | None
    external_tracing: Flag | None

    @field_validator("max_total_mb")
    @classmethod
    def check_log_capacity(cls, value: float | None, info: ValidationInfo) -> float | None:
        rotation = info.data.get("rotation_mb")
        if rotation is not None and value is not None and value < rotation:
            raise PydanticCustomError("config_rule", "日志总容量不能小于单个文件的轮转大小")
        return value


class StorageConfig(_ConfigSection):
    media_dir: Text | None
    media_retention_days: Count | None
    cleanup_interval_seconds: Count | None
    log_dir: Text | None
    export_dir: Text | None
    history_dir: Text | None
    db_pool_size: Count | None
    db_timeout_seconds: PositiveNumber | None


# 系统凭据别名可带路径分隔符。拦截常见的连接串、认证头、口令赋值和令牌前缀；
# 无格式的口令未必能与名称区分，因此这里不尝试读取、比对或验证系统里的密钥。
_SECRET_FORMAT = re.compile(
    r"://|=|[\x00\r\n]|(?:^|\s)[^:\s]+:\S+@|^\s*[0-9a-f]{32,}\s*$|"
    r"(?:^|[\s/\\])(?:bearer\s+|basic\s+|(?:password|passwd|pwd|token|api[_-]?key|secret)\s*:"
    r"|sk[-_]|ei_[a-z0-9_-]+|xm_live_|gh[pousr]_|github_pat_|xox[baprs]-|eyJ[\w-]+\.[\w-]+\.)",
    re.IGNORECASE,
)


# 代码单独打印凭据分组时也不暴露别名。repr 控制调试展示，保存时仍能读取原值。
CredentialName = Annotated[Text | None, Field(repr=False)]


class CredentialRefs(_ConfigSection):
    database: CredentialName
    everyinfra: CredentialName
    haina: CredentialName
    xmedi: CredentialName
    bailian: CredentialName

    @field_validator("*")
    @classmethod
    def check_reference(cls, value: str | None) -> str | None:
        if value is not None and _SECRET_FORMAT.search(value):
            raise PydanticCustomError(
                "config_rule", "只允许填写凭据别名，请将密钥保存到系统凭据管理器"
            )
        return value


class ProjectConfig(_ConfigSection):
    """项目唯一配置文件的完整结构。加载通过只说明结构合法，模块启用另查必填项。"""

    runtime: RuntimeConfig
    model: ModelConfig
    agent: AgentConfig
    sources: SourcesConfig
    research: ResearchConfig
    rag: RagConfig
    memory: MemoryConfig
    budget: BudgetConfig
    logging: LoggingConfig
    storage: StorageConfig
    credential_refs: CredentialRefs = Field(repr=False)
