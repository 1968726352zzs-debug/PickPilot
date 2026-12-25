"""只改需要变动的字段，并把通过校验的完整文件一次性替换到磁盘。"""

from __future__ import annotations

import os
from collections.abc import Mapping
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from pydantic import BaseModel
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from pickpilot.core.config.loader import (
    ConfigDocument,
    parse_document,
    validate_config,
    yaml_codec,
)
from pickpilot.core.config.schema import PriceTier
from pickpilot.core.exceptions import ConfigConflictError, ConfigError


def fields(model: BaseModel, prefix: str = "") -> dict[str, Any]:
    """只把固定配置字段展平成点分路径。角色名等动态键可以含点，视为字典内容。"""
    result: dict[str, Any] = {}
    for name in type(model).model_fields:
        path = f"{prefix}.{name}" if prefix else name
        value = getattr(model, name)
        if isinstance(value, BaseModel):
            result.update(fields(value, path))
        else:
            result[path] = value
    return result


def _fill_context_defaults(tree: CommentedMap, context: BaseModel) -> None:
    """旧 YAML 只读时保持原样。首次实际保存时补齐缺少的参数和对应中文说明。"""
    for name, field in type(context).model_fields.items():
        value = getattr(context, name)
        if name not in tree:
            # 原文件可能写成 prompt_cache: {}。用分行格式给每个新增字段保留同行说明。
            tree.fa.set_block_style()
            tree[name] = CommentedMap() if isinstance(value, BaseModel) else value
            tree.yaml_add_eol_comment(field.description, key=name)
        if isinstance(value, BaseModel):
            # 嵌套配置按固定字段补全，避免把 Pydantic 对象直接交给 YAML 序列化。
            _fill_context_defaults(tree[name], value)


def _price_table(before: CommentedMap, value: dict[str, list[PriceTier]]) -> CommentedMap:
    """按模型名和档位上限保留现有说明。新档位从配置定义生成带注释的 YAML 节点。"""
    if not value:
        return CommentedMap()
    # 空映射原来写成 {}。改成分行格式，方便为每个档位单独写明单位和边界。
    table = before or CommentedMap()
    for name in set(table) - value.keys():
        del table[name]
    for name, tiers in value.items():
        if name not in table:
            table[name] = CommentedSeq()
            table.yaml_add_eol_comment("按单次输入 Token 数选档，币种和版本见 budget。", key=name)
        existing = {row["up_to"]: row for row in table[name]}
        rows = CommentedSeq()
        for tier in tiers:
            row = existing.get(tier.up_to, CommentedMap())
            for key, field in PriceTier.model_fields.items():
                amount = getattr(tier, key)
                if key not in row:
                    row[key] = amount
                    row.yaml_add_eol_comment(field.description, key=key)
                elif row[key] != amount:
                    row[key] = amount
            rows.append(row)
        table[name] = rows
    return table


def _set_field(tree: CommentedMap, path: str, value: Any) -> None:
    """修改一项已通过校验的值。只在可编辑树上操作，运行中的快照不会受到影响。"""
    *parents, key = path.split(".")
    for parent in parents:
        tree = tree[parent]
    before = tree[key]
    if path == "model.context.prices":
        tree[key] = _price_table(before, value)
    elif isinstance(before, CommentedSeq):
        # 来源条件重新排序时，注释必须跟随条件本身，否则中文说明会与真实规则对不上。
        notes = {item: before.ca.items[i] for i, item in enumerate(before) if i in before.ca.items}
        updated = CommentedSeq(value)
        if before.fa.flow_style() or not before:
            updated.fa.set_flow_style()
        for i, item in enumerate(value):
            if item in notes:
                updated.ca.items[i] = notes[item]
            elif path == "sources.supplement.requireAll":
                # 快照不保存私有备注。恢复已移除的额外条件时，补上这条规则的执行含义。
                updated.yaml_add_eol_comment("此项额外条件也必须满足，才能发起补查。", key=i)
        tree[key] = updated
    elif isinstance(before, CommentedMap):
        if not value:
            # 回滚到旧版的空映射时，原分组首行注释还可能挂在子节点上。
            # 换用空节点，只保留父字段的同行说明，避免 YAML 把 {} 写到顶层。
            tree[key] = CommentedMap()
            return
        if not before:
            before.fa.set_flow_style()
        for name in set(before) - set(value):
            del before[name]
        before.update(value)
    else:
        tree[key] = value


def prepare_update(document: ConfigDocument, changes: Mapping[str, Any]) -> ConfigDocument:
    """先一次性校验所有变更，再回写 YAML 树。例如片段长度和重叠长度可以同时调小。"""
    existing = fields(document.config)
    desired = document.config.model_dump()
    for path, value in changes.items():
        if path not in existing:
            raise ConfigError("只允许修改已定义的参数，请检查完整字段路径")
        *parents, key = path.split(".")
        node = desired
        for parent in parents:
            node = node[parent]
        node[key] = value

    validated = validate_config(desired)
    if validated == document.config:
        return document
    _fill_context_defaults(document.tree["model"]["context"], document.config.model.context)
    for path, value in fields(validated).items():
        if existing[path] != value:
            _set_field(document.tree, path, value)

    stream = StringIO()
    yaml_codec().dump(document.tree, stream)
    text = stream.getvalue()
    if b"\r\n" in document.raw:
        text = text.replace("\n", "\r\n")
    encoding = "utf-8-sig" if document.raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    # YAML 会根据字符推断类型。对准备写盘的字节再读一次，防止 "true" 等字符串变成开关。
    candidate = parse_document(text.encode(encoding))
    if candidate.config != validated:
        raise ConfigError("写回 YAML 后配置含义发生变化，请检查字段类型")
    return candidate


def atomic_write(path: Path, data: bytes, *, expected: bytes | None = None) -> None:
    """先在同一目录写完临时文件，再替换目标。写入中断时读者仍可读取原文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
    )
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # 文件锁能协调 PickPilot 的多个进程。普通文本编辑器不会获取锁，因此替换前再核对一次。
        if expected is not None and path.read_bytes() != expected:
            raise ConfigConflictError("配置文件已被其他窗口修改，请重新加载后再保存")
        # Windows 需要先关闭临时文件句柄。临时文件与目标同卷，替换也不需要跨卷复制。
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
