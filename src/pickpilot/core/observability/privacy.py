"""M03 记录前和导出前共用的脱敏步骤。各入口先按业务许可筛选字段，再做这里的兜底。"""

import math
import re
import traceback
import unicodedata
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

_MASK = "[REDACTED]"

# 使用归一化后的键检查，覆盖 Authorization、X-API-Key、access_token 和中文别名。
# 数量字段 input_tokens 等以复数结尾，不应把真实的 token 用量或零值抹掉。
_PRIVATE = re.compile(
    r"authorization|authentication|apikey|password|passwd|secret|credential|cookie|"
    r"privatekey|accesskey|signature|(?:token|sessionid|pwd|otp|auth|cvv)$|"
    r"dburl|databaseurl|dsn$|connectionstring|verificationcode|passcode|smscode|"
    r"order(?:id|no|number|code)|receiver|recipient|consignee|address|mobile|phone|email|"
    r"payment|checkoutimage|checkoutscreen|screenshot|imagebase64|dataurl|"
    r"identitycard|idcard|bankcard|shippinginfo|privatephone|^tel$|^cot$|chainofthought|reasoning(?!tokens)|thinking(?!enabled|tokens)|hiddenstate|scratchpad|"
    r"密码|口令|密钥|凭据|令牌|验证码|订单(?:编号|号|id)|收货|收件|地址|联系方式|"
    r"手机号?|电话|邮箱|身份证|银行卡|结算图|截图|思维链|内部推理|隐藏推理"
)
# 纯文本中一旦发现敏感赋值，整段隐藏，避免只截掉空格前部分或遗漏同一 Cookie 的后续值。
_ASSIGNMENT = re.compile(
    r"""(?:authorization|cookie|x[-_ ]?api[-_ ]?key|api[-_ ]?key|passw(?:or)?d|pwd|"""
    r"""(?:access[-_ ]?|refresh[-_ ]?)?token|secret|signature|session[-_ ]?id|"""
    r"""order[-_ ]?(?:id|no|number)|email|address|phone|otp|verification[-_ ]?code|"""
    r"""chain[-_ ]?of[-_ ]?thought|reasoning(?:[-_ ]?content)?|thinking)"""
    r"""["']?\s*[:=：]|(?:验证码|密钥|密码|口令|订单号|收货地址|收件人|手机号|"""
    r"""电话号码|思维链|隐藏推理)(?:为|是|[:：=\s])|<(?:think|thinking|reasoning|analysis|scratchpad)\b""",
    re.IGNORECASE,
)
_CREDENTIAL = re.compile(
    r"\b(?:bearer|basic)\s+\S+|(?<![a-z0-9])(?:sk[-_]|ei_|xm_live_|gh[pousr]_|github_pat_|xox[baprs]-)"
    r"[\w.\-]+|eyJ[\w-]+\.[\w-]+\.[\w-]+|"
    r"(?:postgres(?:ql)?(?:\+asyncpg)?|mysql|redis|file)://|"
    r"data:[^,;\s]+;base64,|-----BEGIN (?:\w+ )?PRIVATE KEY-----|"
    r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<![0-9])1[3-9]\d{9}(?![0-9])|"
    r"(?:(?<![a-z])[a-z]:[\\/]|[/\\](?:home|Users|root|private|tmp)[\\/])",
    re.IGNORECASE,
)
_HIDDEN_TYPES = {
    "analysis",
    "reasoning",
    "reasoning_content",
    "reasoning_text",
    "thinking",
    "redacted_thinking",
    "chain_of_thought",
    "scratchpad",
}
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def _public_url(match: re.Match[str]) -> str:
    # 删除所有查询参数和片段，不枚举各家供应商的签名字段。不保留带用户信息的 URL。
    try:
        parts = urlsplit(match.group())
        if parts.hostname and parts.username is None and "\\" not in parts.netloc:
            return parts._replace(query="", fragment="").geturl()
    except ValueError:
        pass
    return _MASK


def safe_text(value: str) -> str:
    """只接受文本。未识别对象的 repr、SQL 参数、底层异常原文均不作为日志。"""
    if not isinstance(value, str):
        return _MASK
    text = _URL.sub(_public_url, value)
    probe = unicodedata.normalize("NFKC", text)
    if (
        _ASSIGNMENT.search(probe)
        or _CREDENTIAL.search(probe)
        or re.fullmatch(r"[a-fA-F0-9]{32}", probe)
    ):
        return _MASK
    # JSONL 通过 JSON 编码处理换行。剔除 NUL、孤立代理项和 ANSI 控制符，避免损坏 PostgreSQL 文本。
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", "", text)


def redact_model_role(role: str) -> str:
    """只处理程序指定的模型角色标识。正文中的同名角色仍按隐藏推理整段过滤。"""
    return _MASK if role.casefold() in _HIDDEN_TYPES else safe_text(role)


def redact(data: object) -> Any:
    """对 JSON 结构递归生成独立副本；不改业务对象，未知值和过深/循环结构按敏感数据处理。"""
    return _clean(data, ancestors=set())


def _clean(data: object, *, ancestors: set[int]) -> Any:
    if id(data) in ancestors or len(ancestors) > 32:
        return _MASK
    if isinstance(data, Mapping):
        # 某些模型将内部推理作为单独的消息块返回，具体内容所在键可能只是 text 或 content。
        for key in ("type", "role", "channel"):
            tag = data.get(key)
            if isinstance(tag, str) and tag.casefold() in _HIDDEN_TYPES:
                return {key: _MASK}
        result: dict[str, Any] = {}
        for name, value in data.items():
            if not isinstance(name, str):
                continue
            normalized = unicodedata.normalize("NFKC", name).casefold()
            normalized = re.sub(r"[\W_]", "", normalized)
            key = safe_text(name)
            if _PRIVATE.search(normalized) or key == _MASK:
                result[key] = _MASK
            elif normalized.endswith("id") and isinstance(value, str):
                # 标准追踪标识常为十六进制，数字组合有时与手机号相似。
                result[key] = (
                    value
                    if re.fullmatch(r"(?:[0-9a-fA-F]{16}|[0-9a-fA-F]{32})", value)
                    else safe_text(value)
                )
            else:
                result[key] = _clean(value, ancestors=ancestors | {id(data)})
        return result
    if isinstance(data, (list, tuple)):
        return [_clean(value, ancestors=ancestors | {id(data)}) for value in data]
    if isinstance(data, UUID):
        return str(data)
    if isinstance(data, date):
        return data.isoformat()
    if isinstance(data, Decimal):
        return str(data) if data.is_finite() else None
    if isinstance(data, str):
        return safe_text(data)
    if type(data) is float:
        return data if math.isfinite(data) else None
    if data is None or type(data) in (int, bool):
        return data
    return _MASK


def safe_stack(error: BaseException) -> list[str]:
    """仅保留模块、函数及行号。绝不提取异常正文、源代码、绝对路径和局部变量。"""
    frames: list[str] = []
    if error.__traceback__ is not None:
        for frame, line in traceback.walk_tb(error.__traceback__):
            module = frame.f_globals.get("__name__")
            name = (
                module
                if isinstance(module, str) and module.replace(".", "").isidentifier()
                else "?"
            )
            func = frame.f_code.co_name
            frames.append(safe_text(f"{name}.{func if func.isidentifier() else '?'}:{line}"))
    return frames
