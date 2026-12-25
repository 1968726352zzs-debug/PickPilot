"""项目内的版本化提示词。只编译可信模板，外部资料作为普通数据一次性填入。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from pickpilot.core.config.loader import PROJECT_ROOT
from pickpilot.core.config.schema import TaskEfforts, valid_prompt_version, valid_route_name
from pickpilot.core.exceptions import PromptError

if TYPE_CHECKING:
    from langchain_core.prompts import ChatPromptTemplate


@dataclass(frozen=True, slots=True)
class RenderedPrompt:
    """只有版本信息和模板摘要可以用于追踪。正文可能包含用户资料，不参与对象打印。"""

    task: str
    version: str
    common_version: str
    digest: str
    system: str = field(repr=False)
    user: str = field(repr=False)
    context_version: str | None = None
    cache_boundaries: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class _Template:
    names: tuple[str, ...]
    digest: str
    chat: ChatPromptTemplate = field(repr=False)


# 文件只支持“中文标签 {{ 变量名 }}”。禁止表达式、属性访问、下标和格式化指令。
_FIELD = re.compile(r"([^{}]+?)\s*\{\{\s*([a-z][a-z0-9_]*)\s*\}\}")
# JSON 已转义换行和引号。再转义标签及其他换行符，避免一条评论提前闭合资料区。
_ESCAPE = str.maketrans({c: f"\\u{ord(c):04x}" for c in "<>&\x85\u2028\u2029"})


def _ordered(value: object) -> object:
    # 同一商品从不同来源进入时，字典的插入顺序可能不同。只对字符串键的对象做稳定排序。
    # 数组顺序可能表达价格排名、时间或画面先后，不能为了命中率给它们重新排序。
    if isinstance(value, dict):
        keys = sorted(value) if all(isinstance(k, str) for k in value) else list(value)
        return {k: _ordered(value[k]) for k in keys}
    if isinstance(value, (list, tuple)):
        return [_ordered(item) for item in value]
    return value


def encode_variable(name: str, value: object) -> str:
    # 允许空列表表示未采集到评论，允许 0 表示明确数值。缺失信息不能偷偷变成空字符串。
    if value is None or (isinstance(value, str) and not value.strip()):
        raise PromptError(f"提示词变量 {name} 不能为空")
    try:
        text = json.dumps(
            _ordered(value), ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        text.encode("utf-8")  # 提前发现无法发送的孤立代理字符，避免预留费用后才失败。
    except (TypeError, ValueError, RecursionError):
        raise PromptError(f"提示词变量 {name} 需要可编码的 JSON 数据") from None
    return text.translate(_ESCAPE)


def _compile(common: str, source: str, location: str) -> _Template:
    # 公共和任务说明都固定在系统消息。若误把变量写进这一段，直接拒绝加载。
    instructions, separator, fields = source.partition("\n---\n")
    system = common + "\n\n" + instructions.strip()
    if not separator or not instructions.strip() or "{" in system or "}" in system:
        raise PromptError(f"请检查 {location} 的静态说明和分隔行，变量只能放在资料区")

    names: list[str] = []
    lines = ["<external_data>"]
    for line in fields.splitlines():
        match = _FIELD.fullmatch(line.strip())
        if not match or not match[1].strip() or match[2] in names:
            raise PromptError(f"请检查 {location} 的变量，每行需要标签和一个不重复的变量名")
        label, name = match.groups()
        names.append(name)
        # 只从通过校验的变量名生成 LangChain 占位符。统一加前缀以避开保留参数。
        lines.append(label.strip() + " {data_" + name + "}")
    if not names:
        raise PromptError(f"{location} 缺少资料字段")
    lines.append("</external_data>")

    # 只调用本地格式化接口，不触发模型、回调链或外部追踪服务。
    from langchain_core.messages import SystemMessage
    from langchain_core.prompts import ChatPromptTemplate

    human = "\n".join(lines)
    chat = ChatPromptTemplate.from_messages(
        [SystemMessage(content=system), ("human", human)], template_format="f-string"
    )
    # 摘要覆盖实际参与格式化的两段模板，不包含用户输入。同版本内容变化时也能追查。
    digest = sha256((system + "\0" + human).encode()).hexdigest()
    return _Template(tuple(names), digest, chat)


class PromptRegistry:
    """一份模型服务对应一份版本配置。按需加载并缓存编译结果，多个任务可并行填值。"""

    def __init__(self, versions: Mapping[str, str], *, project_root: Path = PROJECT_ROOT) -> None:
        self._versions = dict(versions)
        if not all(valid_prompt_version(k, v) for k, v in self._versions.items()):
            raise PromptError("请检查 agent.prompt_versions 的任务名、角色和版本")
        self._root = project_root.resolve() / "prompts"
        self._common: str | None = None
        self._context: tuple[str, ...] | None = None
        self._templates: dict[tuple[str, str], _Template] = {}
        self._lock = Lock()

    def _read(self, name: str, version: str) -> str:
        # name 仅取内置任务或 common，版本只来自已校验的配置。拒绝目录联接和文件链接跳转。
        path = self._root / name / f"{version}.md"
        try:
            if path.resolve(strict=True) != path or not path.is_file():
                raise PromptError(f"模板 {name}/{version}.md 必须位于项目内的原始目录")
            text = path.read_text(encoding="utf-8-sig").strip()
        except (OSError, RuntimeError, UnicodeError):
            raise PromptError(
                f"无法读取 prompts/{name}/{version}.md，请核对文件和 UTF-8 编码"
            ) from None
        if not text or "\x00" in text:
            raise PromptError(f"模板 {name}/{version}.md 为空或包含无效字符")
        return text

    def _load(self, task: str, role: str | None) -> tuple[str, str, _Template]:
        if not isinstance(task, str) or task not in TaskEfforts.model_fields:
            raise PromptError("未注册的提示词任务")
        if role is not None and (not isinstance(role, str) or not valid_route_name(role)):
            raise PromptError("提示词角色需要使用简短标识")
        # 同一角色可能处理多种任务。覆盖键必须同时命中任务和角色，避免串用模板。
        version = self._versions.get(f"{task}@{role}") if role else None
        version = version or self._versions.get(task)
        common_version = self._versions.get("common")
        if not version or not common_version:
            raise PromptError(f"请在 agent.prompt_versions 配置 common 和 {task} 的版本")

        with self._lock:
            if self._common is None:
                self._common = self._read("common", common_version)
                if "\n---\n" in self._common or "{" in self._common or "}" in self._common:
                    self._common = None
                    raise PromptError("公共模板只能包含静态说明")
            key = (task, version)
            if key not in self._templates:
                self._templates[key] = _compile(
                    self._common, self._read(task, version), f"{task}/{version}.md"
                )
            return version, common_version, self._templates[key]

    def _context_rules(self) -> tuple[str, ...]:
        """分批规则只从已校验的项目文件读取，不允许调用方拼接任意系统指令。"""
        version = self._versions.get("context")
        if not version:
            raise PromptError("请在 agent.prompt_versions 配置 context 版本")
        with self._lock:
            if self._context is None:
                source = self._read("context", version)
                rules = tuple(part.strip() for part in source.split("\n---\n"))
                if len(rules) != 3 or not all(rules) or "{" in source or "}" in source:
                    raise PromptError("上下文模板需要裁剪、压缩、汇总三段静态说明")
                self._context = rules
            return self._context

    def contextualize(
        self, prompt: RenderedPrompt, *, field: str, stage: str, sampled: bool
    ) -> RenderedPrompt:
        """任务规则保持不变，只补充本阶段的目标。摘要和原始记录仍由用户消息承载。"""
        if stage == "single" and not sampled:
            return prompt
        if stage not in ("single", "summary", "merge") or not re.fullmatch(
            r"[a-z][a-z0-9_]*", field
        ):
            raise PromptError("上下文处理阶段或字段无效")
        trimmed, summary, merge = self._context_rules()
        rules = [trimmed] if sampled else []
        if stage != "single":
            rules += [f"本轮处理的资料字段为 {field}。", summary if stage == "summary" else merge]
        extra = "\n".join(rules)
        return replace(
            prompt,
            system=prompt.system + "\n\n" + extra,
            context_version=self._versions["context"],
            digest=sha256((prompt.digest + "\0" + extra).encode()).hexdigest(),
        )

    def check(self) -> dict[str, tuple[str, ...]]:
        """离线检查所有任务及角色覆盖，返回各模板要求的变量名。"""
        if "context" in self._versions:
            self._context_rules()
        keys = [*TaskEfforts.model_fields, *(k for k in self._versions if "@" in k)]
        result = {}
        for key in keys:
            task, _, role = key.partition("@")
            result[key] = self._load(task, role or None)[2].names
        return result

    def render(
        self, task: str, variables: Mapping[str, object], *, role: str | None = None
    ) -> RenderedPrompt:
        """严格核对字段后只替换一次。评论里的花括号、假角色等始终是用户消息的内容。"""
        version, common_version, template = self._load(task, role)
        if not isinstance(variables, Mapping):
            raise PromptError("请用字典提供模板变量")
        missing = [name for name in template.names if name not in variables]
        if missing:
            raise PromptError(f"{task} 缺少提示词变量 " + "、".join(missing))
        if len(variables) != len(template.names):
            # 未知键也可能带有隐私信息，错误中不回显它。
            raise PromptError(f"{task} 包含模板未声明的变量")
        values = {"data_" + name: encode_variable(name, variables[name]) for name in template.names}
        system, user = template.chat.format_messages(**values)
        if not isinstance(system.content, str) or not isinstance(user.content, str):
            raise PromptError("提示词应生成两条文本消息")
        # 只从模板已知字段推导边界，绝不扫描用户正文。v3 的前两段为商品和评论，
        # 用户需求在最后一行变量里。未确认顺序的模板（尤其报价、结算）继续使用隐式缓存。
        boundaries: tuple[int, ...] = ()
        if (
            task == "review_analysis"
            and version == "v3"
            and template.names
            == (
                "product_name",
                "product_claims",
                "reviews",
                "user_requirement",
            )
        ):
            # 变量里的换行已编码，不会改变行数。第 0 行是资料开始标签。
            lines = user.content.split("\n")
            if len(lines) == len(template.names) + 2:
                product_end = sum(len(line) + 1 for line in lines[:3])
                boundaries = (product_end, product_end + len(lines[3]) + 1)
        return RenderedPrompt(
            task,
            version,
            common_version,
            template.digest,
            system.content,
            user.content,
            cache_boundaries=boundaries,
        )
