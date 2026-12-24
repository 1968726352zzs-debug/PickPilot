"""规范化查询身份与结果。缓存键只保留不可逆摘要，避免把原始筛选条件写进日志。"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import UUID

from pydantic import ConfigDict, JsonValue, TypeAdapter, ValidationError

from pickpilot.core.exceptions import CacheError, StorageError

from .scope import scope_digest

_DOCUMENT = TypeAdapter(dict[str, JsonValue], config=ConfigDict(strict=True, allow_inf_nan=False))


def _json_object(value: dict[str, Any]) -> dict[str, Any]:
    try:
        # 递归复制并拒绝非字符串键、非有限浮点数等 JSON 无法无损往返的内容。
        return _DOCUMENT.validate_python(value)
    except ValidationError:
        raise CacheError("缓存参数和结果须为有效的 JSON 对象") from None


@dataclass(frozen=True, init=False)
class CacheKey:
    """variant 要能区分具体型号、套餐和店铺。params 应含处理版本及影响答案的全部条件。

    不包含调研轮次，以便同一选购继续调查时复用仍适用的资料。授权范围须由可信调用层
    传入，权限或来源变更时撤销旧标识。派生自附件的结果还须绑定 file_id。
    """

    case_id: UUID
    scope_hash: str
    key_hash: str
    is_price: bool
    file_id: UUID | None

    def __init__(
        self,
        *,
        case_id: UUID,
        variant: str,
        source: str,
        scope: str,
        operation: str,
        params: dict[str, Any],
        is_price: bool = False,
        file_id: UUID | None = None,
    ) -> None:
        if (
            not isinstance(case_id, UUID)
            or type(is_price) is not bool
            or (file_id is not None and not isinstance(file_id, UUID))
            or any(
                not isinstance(part, str) or not part.strip()
                for part in (variant, source, operation)
            )
        ):
            raise CacheError("请明确选购、商品版本、来源、处理类型和报价标识")
        try:
            digest = scope_digest(scope)
        except (StorageError, UnicodeError):
            raise CacheError("请提供本次选购的有效授权范围") from None
        # JSON 数组保留字段边界，字典排序后不受参数插入顺序影响，列表顺序仍有业务意义。
        # 构造时只计算一次摘要，调用方随后修改原字典也不能改变正在进行的查询身份。
        identity = [
            variant,
            source,
            operation,
            is_price,
            file_id.hex if file_id else None,
            _json_object(params),
        ]
        try:
            encoded = json.dumps(identity, sort_keys=True, allow_nan=False, separators=(",", ":"))
        except (ValueError, RecursionError):
            raise CacheError("查询参数无法规范化") from None
        object.__setattr__(self, "case_id", case_id)
        object.__setattr__(self, "scope_hash", digest)
        object.__setattr__(self, "key_hash", sha256(encoded.encode()).hexdigest())
        object.__setattr__(self, "is_price", is_price)
        object.__setattr__(self, "file_id", file_id)


@dataclass(frozen=True)
class CacheValue:
    """loader 只返回核验过的成功摘要。expires_at 取来源、授权和优惠截止时间中最早的一项。"""

    value: dict[str, Any] = field(repr=False)
    observed_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class CacheResult(CacheValue):
    """hit 供后续费用账本辨别是否真正发起了新请求。"""

    hit: bool


# 这里只兜底阻止明显的认证字段与私密资料。调用层仍须先按来源许可筛选可留存字段，
# 不能把完整 HTTP 应答、原始身份信息、私有截图或模型隐藏推理当作摘要交给缓存。
_PRIVATE_KEYS = {
    "authorization",
    "cookie",
    "setcookie",
    "apikey",
    "xapikey",
    "xauthtoken",
    "secret",
    "password",
    "accesstoken",
    "refreshtoken",
    "token",
    "phone",
    "address",
    "orderid",
    "验证码",
    "订单号",
    "收货地址",
    "手机号",
}
_PRIVATE_VALUE = re.compile(
    r"\b(?:bearer|basic)\s+\S+|[?&](?:signature|sign|access_token|token|api_key|x-amz-signature)=",
    re.IGNORECASE,
)


def _check_summary(item: object) -> None:
    if isinstance(item, dict):
        for name, value in item.items():
            if re.sub(r"[-_\s]", "", name.casefold()) in _PRIVATE_KEYS:
                raise CacheError("结果含有不可保存的字段，请先脱敏")
            _check_summary(value)
    elif isinstance(item, list):
        for value in item:
            _check_summary(value)
    elif isinstance(item, str) and _PRIVATE_VALUE.search(item):
        raise CacheError("结果含有认证信息，请先脱敏")


def summary(payload: dict[str, Any]) -> dict[str, Any]:
    clean = _json_object(payload)
    _check_summary(clean)
    return clean
