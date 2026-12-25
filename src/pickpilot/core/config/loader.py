"""把项目配置读成可编辑的 YAML 文档，以及供业务代码使用的强类型对象。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.constructor import DuplicateKeyError
from ruamel.yaml.error import MarkedYAMLError, YAMLError
from ruamel.yaml.tokens import AliasToken, AnchorToken, TagToken

from pickpilot.core.config.schema import ProjectConfig
from pickpilot.core.exceptions import ConfigError

# 从此文件向上依次是 config、core、pickpilot、src、项目根目录。
# 由源码的位置定位文件，IDE、命令行和以后的后台任务可以从不同工作目录启动。
PROJECT_ROOT = Path(__file__).resolve().parents[4]


@dataclass(frozen=True, repr=False)
class ConfigDocument:
    """保留同一份文件的三种视图，只在配置模块内部传递。

    raw 用于判断编辑期间磁盘是否变化，tree 用于保留注释，config 用于类型安全的访问。
    如果直接把 Pydantic 导出的普通字典重新写成 YAML，就会丢掉用户的补充说明。
    """

    raw: bytes
    tree: CommentedMap
    config: ProjectConfig

    @property
    def digest(self) -> str:
        # 连注释、换行符也参与比较。另一个窗口只改了备注，同样值得保留。
        return sha256(self.raw).hexdigest()


def yaml_codec() -> YAML:
    """每次操作创建独立解析器，避免一次语法错误影响下一次重新加载。"""
    yaml = YAML(typ="rt")
    yaml.allow_duplicate_keys = False
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096  # 避免自动折行把原来同一行的中文说明推到下一行。
    # ruamel 默认把空值写成空白。显式写回 null，方便读者区分未定值和漏填。
    yaml.representer.add_representer(
        type(None), lambda dumper, _: dumper.represent_scalar("tag:yaml.org,2002:null", "null")
    )
    return yaml


def _field_path(parts: tuple[str | int, ...]) -> str:
    # 未知键也来自文件，不能直接把任意字符串写进日志。仅展示常规字段名及数组序号。
    return (
        ".".join(
            str(part) if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,47}|\d+", str(part)) else "字段"
            for part in parts
        )
        or "根节点"
    )


_HINTS = {
    "missing": "缺少必需字段。尚未定值的可空字段请写 null",
    "extra_forbidden": "未知字段，请检查拼写",
    "int_type": "应填写整数，数字两边无需引号",
    "float_type": "应填写数值",
    "bool_type": "开关只接受 true 或 false",
    "string_type": "应填写字符串",
    "string_too_short": "内容不能为空",
    "list_type": "应填写列表",
    "dict_type": "应填写键值映射",
    "model_type": "该分组应包含下一级配置项",
    "literal_error": "不属于允许的选项，请核对该项中文说明",
    "finite_number": "必须是有限数值",
}


def validate_config(values: Any) -> ProjectConfig:
    """读文件、保存和回滚共用同一套规则，防止不同入口接受不同的配置。"""
    try:
        return ProjectConfig.model_validate(values)
    except ValidationError as exc:
        problems = []
        # str(exc) 可能带上整段输入。错误位置可以展示，原始输入和第三方异常不外传。
        for error in exc.errors(include_input=False, include_url=False):
            kind = error["type"]
            hint = _HINTS.get(kind, "类型或取值不符合该项的配置要求")
            if kind == "config_rule":
                # schema.py 中专门用这个类型标记由我们编写、未拼接输入值的中文提示。
                hint = error["msg"]
            for name, label in (("gt", "大于"), ("ge", "不小于"), ("lt", "小于"), ("le", "不大于")):
                bound = (error.get("ctx") or {}).get(name)
                if isinstance(bound, (int, float)):
                    hint = f"数值必须{label} {bound}"
            problems.append(f"{_field_path(error['loc'])}　{hint}")
        raise ConfigError("配置校验失败\n" + "\n".join(problems)) from None


def _check_note(tree: CommentedMap, key: str, lines: list[str], path: str) -> None:
    # 只检查 YAML 解析器识别出的注释，字符串值里的“# 中文”不能冒充说明。
    line, _ = tree.lc.key(key)
    comment = tree.ca.items.get(key)
    token = comment[2] if comment else None
    if (
        not token
        or token.start_mark.line != line
        or not re.search(r"[\u4e00-\u9fff]", lines[line][token.start_mark.column :])
    ):
        raise ConfigError(f"{path}　第 {line + 1} 行需要同行中文注释")


def _check_comments(
    tree: CommentedMap, model: BaseModel, lines: list[str], prefix: str = ""
) -> None:
    """检查固定参数和各模型价表的说明。自定义角色名等用户数据沿用父字段说明。"""
    for key in type(model).model_fields:
        # 必填键已由 schema 检查，旧版文件中尚未出现的可选参数没有对应的 YAML 行。
        if key not in tree:
            continue
        path = f"{prefix}.{key}" if prefix else key
        _check_note(tree, key, lines, path)
        value = getattr(model, key)
        if isinstance(value, BaseModel):
            _check_comments(tree[key], value, lines, path)
        elif path == "model.context.prices":
            # 模型名称可带点，直接用原键查找。价格单位和输入边界均需独立说明。
            for name, tiers in value.items():
                group = f"{path}.{name}"
                _check_note(tree[key], name, lines, group)
                for index, tier in enumerate(tiers):
                    _check_comments(tree[key][name][index], tier, lines, f"{group}.{index}")
        elif path == "sources.supplement.requireAll":
            # 六项许可与证据条件具有独立含义，各自的中文说明也需要保留。
            items: CommentedSeq = tree[key]
            for index in range(len(items)):
                row, _ = items.lc.item(index)
                entry = items.ca.items.get(index)
                note = entry[0] if entry else None
                if (
                    not note
                    or note.start_mark.line != row
                    or not re.search(r"[\u4e00-\u9fff]", lines[row][note.start_mark.column :])
                ):
                    raise ConfigError(f"{path}.{index}　第 {row + 1} 行需要同行中文注释")


def parse_document(raw: bytes) -> ConfigDocument:
    """只接受单个、无引用的配置树。语法错误只提示行列，避免把出错那行的值打印出来。"""
    try:
        text = raw.decode("utf-8-sig")
        # 不能让两个不同字段指向同一块可变数据，否则修改一个参数会悄悄改变另一项。
        for token in yaml_codec().scan(StringIO(text)):
            if isinstance(token, (AliasToken, AnchorToken, TagToken)):
                raise ConfigError(f"第 {token.start_mark.line + 1} 行不支持 YAML 锚点、别名或标签")
        tree = yaml_codec().load(text)
    except UnicodeDecodeError:
        raise ConfigError("config/config.yaml 需使用 UTF-8 编码") from None
    except MarkedYAMLError as exc:
        mark = exc.problem_mark
        where = f"第 {mark.line + 1} 行第 {mark.column + 1} 列" if mark else ""
        hint = "YAML 语法错误，请检查缩进和标点"
        if isinstance(exc, DuplicateKeyError):
            hint = "存在重复键，每个参数只能出现一次"
            if mark and mark.line < len(text.splitlines()):
                name = text.splitlines()[mark.line][mark.column :].partition(":")[0].strip()
                hint += f"（{_field_path((name,))}）"
        raise ConfigError(f"config/config.yaml {where} {hint}") from None
    except (YAMLError, ValueError, OverflowError, RecursionError, AssertionError):
        raise ConfigError("config/config.yaml 无法解析，请检查 YAML 格式") from None
    if not isinstance(tree, CommentedMap):
        raise ConfigError("config/config.yaml 根节点必须是包含各模块的映射")
    config = validate_config(tree)
    _check_comments(tree, config, text.splitlines())
    return ConfigDocument(raw=raw, tree=tree, config=config)


def read_document(path: Path) -> ConfigDocument:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ConfigError(f"找不到项目配置文件 {path}") from None
    except OSError:
        raise ConfigError(f"无法读取 {path}，请检查文件权限") from None
    return parse_document(raw)
