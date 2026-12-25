"""定义 config/config.yaml 的结构与业务约束，不负责读文件、访问凭据或发起请求。

Pydantic v2 中，写成「类型 | None」且不提供默认值，表示键必须出现，但值可为 null。
这样能区分漏写字段和暂未定值，也不会把 null 自动变成 0、空列表或已获授权。
"""

import logging
import re
from itertools import pairwise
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


# 请求带有真实凭据，只接受北京地域的百炼兼容接口。完整匹配也会拒绝 URL 用户信息、
# 相似域名、查询参数和额外路径，避免配置误填时把密钥发送到其他站点。
_BAILIAN_URL = re.compile(
    r"https://(?:dashscope\.aliyuncs\.com|[a-z0-9][a-z0-9-]{0,61}[a-z0-9]\.cn-beijing\.maas\.aliyuncs\.com)"
    r"/compatible-mode/v1"
)


Effort = Literal["off", "low", "high", "xhigh"]


class TaskEfforts(_ConfigSection):
    """只接受项目定义的任务种类。对应 YAML 的每一项都可以单独编辑和回滚。"""

    general: Effort
    user_intent: Effort
    planning: Effort
    product_extraction: Effort
    review_analysis: Effort
    price_analysis: Effort
    image_analysis: Effort
    video_frames: Effort
    evidence_conflict: Effort
    buying_advice: Effort
    report_polish: Effort


class EffortProfile(_ConfigSection):
    """开启思考时，推理和公开回答共用单次输出上限。"""

    max_tokens: Count
    timeout_seconds: PositiveNumber


def valid_route_name(value: str) -> bool:
    # 角色和模型名会进入调研档案。角色支持中文，但不得携带密钥、路径或任意提示词。
    return bool(re.fullmatch(r"[\w][\w.-]{0,63}", value) and not _SECRET_FORMAT.search(value))


class RoutingConfig(_ConfigSection):
    tasks: TaskEfforts
    low: EffortProfile
    high: EffortProfile
    xhigh: EffortProfile
    max_images: Count
    max_image_bytes: Count
    max_total_bytes: Count
    unavailable_models: list[Text]

    @field_validator("unavailable_models")
    @classmethod
    def check_unavailable(cls, names: list[str]) -> list[str]:
        if not all(valid_route_name(name) for name in names):
            raise PydanticCustomError("config_rule", "停用列表只能包含模型标识")
        return names


def _valid_model_name(value: str) -> bool:
    # 模型名会出现在配置快照和价表中，两处都不允许网址、空白或密钥。
    return bool(
        re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", value) and not _SECRET_FORMAT.search(value)
    )


class PriceTier(_ConfigSection):
    """单次输入量决定整次调用的输入和输出单价，币种和版本由 budget 统一管理。"""

    up_to: Count = Field(description="本档输入 Token 上限，包含边界，须为递增的正整数。")
    input_per_million: PositiveNumber = Field(description="每百万输入 Token 的单价，须大于 0。")
    output_per_million: PositiveNumber = Field(description="每百万输出 Token 的单价，须大于 0。")
    # 读取和写入分别定价。缺价表示尚未核实，不能以 0、普通输入价或其他档位的值代替。
    implicit_read_per_million: PositiveNumber | None = Field(
        default=None,
        description="每百万隐式缓存读取 Token 的单价，须大于 0 且不高于普通输入价，未知填 null。",
    )
    cache_read_per_million: PositiveNumber | None = Field(
        default=None, description="每百万显式缓存读取 Token 的单价，须大于 0，未知填 null。"
    )
    cache_write_5m_per_million: PositiveNumber | None = Field(
        default=None, description="每百万显式缓存写入 Token 的 5 分钟单价，须大于 0，未知填 null。"
    )
    cache_write_1h_per_million: PositiveNumber | None = Field(
        default=None, description="每百万显式缓存写入 Token 的 1 小时单价，须大于 0，未知填 null。"
    )

    @field_validator("implicit_read_per_million")
    @classmethod
    def check_implicit_rate(cls, value: float | None, info: ValidationInfo) -> float | None:
        # 隐式缓存按普通输入单价预留，命中后不能比未命中更贵。显式读写另算预留上限。
        regular = info.data.get("input_per_million")
        if value is not None and regular is not None and value > regular:
            raise PydanticCustomError("config_rule", "隐式缓存读取单价不能高于 input_per_million")
        return value


def _check_price_tiers(tiers: list[PriceTier]) -> list[PriceTier]:
    # 自动计价按最大可用输入估算上界。若高档单价回落，短输入反而可能比估算值更贵。
    for lower, upper in pairwise(tiers):
        if upper.up_to <= lower.up_to:
            raise PydanticCustomError("config_rule", "同一模型的 up_to 必须严格递增")
    # 每种费率独立比较。跳过未定价的档位，但保留上次已知值，防止隔档降价绕过检查。
    for name in PriceTier.model_fields:
        if not name.endswith("_per_million"):
            continue
        previous: float | None = None
        for tier in tiers:
            rate = getattr(tier, name)
            if rate is None:
                continue
            if previous is not None and rate < previous:
                raise PydanticCustomError("config_rule", f"同一模型各档 {name} 不得递减")
            previous = rate
    return tiers


PriceTiers = Annotated[list[PriceTier], Field(min_length=1), AfterValidator(_check_price_tiers)]
Ratio = Annotated[Number, Field(gt=0, lt=1)]


class PromptCacheConfig(_ConfigSection):
    """模型前缀缓存策略只决定候选方案，实际调用仍须检查预算和授权。"""

    mode: Literal["implicit", "explicit", "auto"] = Field(
        default="auto",
        description="implicit 用隐式缓存，explicit 申请显式缓存，auto 按复用成本选择。",
    )
    ttl: Literal["5m", "1h"] = Field(
        default="5m", description="显式缓存有效期，5m 表示 5 分钟，1h 表示 1 小时。"
    )
    min_prefix_tokens: Annotated[Count, Field(ge=1024)] = Field(
        default=1024, description="稳定前缀的最小 Token 数，至少 1024。"
    )
    min_reuses: Count = Field(default=1, description="预计后续复用次数的门槛，须为正整数。")
    wait_seconds: NonNegativeNumber = Field(
        default=3.0, description="并发请求等待同一前缀创建的最长秒数，0 不等待。"
    )
    max_entries: Count = Field(default=128, description="本地前缀登记表的记录数上限，须为正整数。")


class ContextConfig(_ConfigSection):
    """本地保护值单独维护，不能把这些估算写成供应商实际报告的用量。"""

    reserve_tokens: ZeroOrMore
    image_tokens: Count
    max_calls: Count
    # 兼容仅含上述三项的旧 YAML。新增字段的说明也用于首次保存旧配置时补齐同行注释。
    target_ratio: Ratio = Field(
        default=0.60, description="可用输入预算的目标占比，须大于 0 且小于 pressure_ratio。"
    )
    pressure_ratio: Ratio = Field(
        default=0.80,
        validate_default=True,
        description="进入高压力区的输入占比，须大于 target_ratio 且小于 1。",
    )
    recent_tokens: ZeroOrMore | None = Field(
        default=None,
        description="近期消息的保护额度，单位 Token。null 按剩余预算选择，0 不额外保护。",
    )
    # 旧配置、旧快照从未选择过显式写入。缺整个分组时继续只用隐式缓存。
    prompt_cache: PromptCacheConfig = Field(
        default_factory=lambda: PromptCacheConfig(mode="implicit"),
        description="模型前缀缓存策略，配置不代表付费授权。",
    )
    prices: dict[Text, PriceTiers] = Field(
        default_factory=dict,
        description="各模型按输入 Token 上限升序定价，单价不得递减。空映射表示由调用方提供费用估算。",
    )

    @field_validator("pressure_ratio")
    @classmethod
    def check_pressure(cls, value: float, info: ValidationInfo) -> float:
        # 即使只显式调大目标占比，也要和缺省压力阈值比较。
        target = info.data.get("target_ratio")
        if target is not None and value <= target:
            raise PydanticCustomError("config_rule", "压力阈值必须大于 model.context.target_ratio")
        return value

    @field_validator("prices", mode="before")
    @classmethod
    def check_price_keys(cls, value: object) -> object:
        # 先检查动态键，避免嵌套档位的校验错误把不安全的模型名拼到字段路径里。
        if isinstance(value, dict) and not all(
            isinstance(name, str) and _valid_model_name(name) for name in value
        ):
            raise PydanticCustomError("config_rule", "价表键只能填写百炼模型标识")
        return value


class ModelConfig(_ConfigSection):
    base_url: Text | None = Field(repr=False)
    text: Text | None
    vision: Text | None
    speech: Text | None
    role_overrides: dict[Text, Text]
    fallback_order: list[Text]
    # 百炼兼容接口的通用温度区间，0 表示明确设置，null 则让模型使用自身默认值。
    temperature: Annotated[Number, Field(ge=0, lt=2)] | None
    max_tokens: Count | None
    context_tokens: Count | None
    context: ContextConfig
    timeout_seconds: PositiveNumber | None
    vision_timeout_seconds: PositiveNumber | None
    routing: RoutingConfig

    @field_validator("base_url")
    @classmethod
    def check_bailian_url(cls, value: str | None) -> str | None:
        if value is not None and not _BAILIAN_URL.fullmatch(value):
            raise PydanticCustomError("config_rule", "请填写百炼北京地域的 HTTPS 兼容接口根地址")
        return value

    @field_validator("text", "vision")
    @classmethod
    def check_model_name(cls, value: str | None) -> str | None:
        if value is not None and not _valid_model_name(value):
            raise PydanticCustomError("config_rule", "请填写百炼模型标识，不能包含空白、网址或密钥")
        return value

    @field_validator("role_overrides")
    @classmethod
    def check_roles(cls, roles: dict[str, str]) -> dict[str, str]:
        if not all(valid_route_name(s) for pair in roles.items() for s in pair):
            raise PydanticCustomError("config_rule", "角色与模型只允许填写简短标识")
        return roles

    @field_validator("fallback_order")
    @classmethod
    def check_fallback(cls, names: list[str]) -> list[str]:
        if len(set(names)) != len(names) or not all(valid_route_name(s) for s in names):
            raise PydanticCustomError("config_rule", "备用列表需要填写不重复的模型标识")
        return names


def valid_prompt_version(key: str, version: str) -> bool:
    """只允许内置任务和数字版本。角色仅用于匹配配置，不参与拼接文件路径。"""
    if not isinstance(key, str) or not isinstance(version, str):
        return False
    if not re.fullmatch(r"v[1-9][0-9]*", version):
        return False
    if key in ("common", "context"):
        return True
    task, separator, role = key.partition("@")
    return task in TaskEfforts.model_fields and (not separator or valid_route_name(role))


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

    @field_validator("prompt_versions")
    @classmethod
    def check_prompt_versions(cls, versions: dict[str, str]) -> dict[str, str]:
        # 旧配置的空映射仍允许直接发送文本。使用模板时必须明确指定所用版本。
        if not all(valid_prompt_version(k, v) for k, v in versions.items()):
            raise PydanticCustomError(
                "config_rule", "提示词键须为 common、context、任务名或任务名@角色，版本须形如 v1"
            )
        return versions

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
