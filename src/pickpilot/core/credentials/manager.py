"""从配置别名按需读取凭据。配置加载、展示和快照都无需访问系统凭据。"""

import ctypes
import sys
from collections.abc import Callable, Mapping
from ctypes import wintypes

from pydantic import SecretStr

from pickpilot.core.exceptions import CredentialError

_CRED_TYPE_GENERIC = 1
_ERROR_NOT_FOUND = 1168


class _CredentialW(ctypes.Structure):
    """Win32 CREDENTIALW 的前半部分，仅读取到 CredentialBlob 字段。"""

    # 指针与 DWORD 在 64 位平台上宽度不同。保持原生对齐，不能自行紧凑排列。
    # 缓冲区由系统分配，Python 只按字段偏移访问它，无需声明后面未使用的字段。
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p),
    ]


def _read_windows(target: str) -> str | None:
    """仅读当前用户的一条通用凭据，目标不存在时返回 None。"""
    if sys.platform != "win32":
        raise NotImplementedError

    # 在读取时才加载系统库。use_last_error 让 ctypes 保存本次调用的线程错误码。
    api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    pointer = ctypes.POINTER(_CredentialW)
    api.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(pointer),
    ]
    api.CredReadW.restype = wintypes.BOOL
    api.CredFree.argtypes = [ctypes.c_void_p]
    api.CredFree.restype = None

    # CredReadW 的最后一个参数是输出地址，成功时系统把凭据指针写到这里。
    credential = pointer()
    if not api.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(credential)):
        if ctypes.get_last_error() == _ERROR_NOT_FOUND:
            return None
        raise OSError

    try:
        record = credential.contents
        if not record.CredentialBlobSize:
            return ""
        if not record.CredentialBlob:
            raise ValueError
        # 通用凭据是带字节长度的二进制块。按约定严格解码，避免越界查找字符串终止符。
        return ctypes.string_at(record.CredentialBlob, record.CredentialBlobSize).decode(
            "utf-16-le"
        )
    finally:
        # 系统只分配了一整块内存。即使解码失败也必须释放它，不能单独释放 Blob。
        api.CredFree(credential)


class CredentialManager:
    """仅允许按已配置的服务名取值。注入的后端接收目标别名，缺失时返回 None。"""

    def __init__(
        self,
        aliases: Mapping[str, str | None],
        backend: Callable[[str], str | None] | None = None,
    ) -> None:
        # 固定当前版本的映射，外部再修改原字典也无法改变本实例可访问的目标。
        self._aliases = dict(aliases)
        self._backend = _read_windows if backend is None else backend

    def get(self, service: str) -> SecretStr:
        """每次按需读取，不缓存明文。仅在调用目标服务时才应解开 SecretStr。"""
        if service not in self._aliases:
            raise CredentialError("未知的凭据服务，请检查服务名。")
        target = self._aliases[service]
        # Windows 用空字符标记目标名末尾，含空字符的别名可能误读另一个目标。
        if not target or target.isspace() or "\x00" in target:
            raise CredentialError("请在 credential_refs 中配置有效的凭据别名。")

        try:
            value = self._backend(target)
        except NotImplementedError:
            message = "当前平台不支持该凭据后端，内置后端仅支持 Windows。"
        except Exception:
            # 系统、解码器或注入的后端都可能在异常中携带敏感内容。
            message = "读取凭据失败，请检查当前用户的访问权限和凭据格式。"
        else:
            if value is None:
                message = "找不到凭据，请核对当前用户和凭据别名。"
            elif not value or value.isspace():
                message = "凭据内容为空，请检查系统凭据管理器。"
            else:
                return SecretStr(value)

        # 在 except 块外抛出，避免原始异常被保存在 __context__ 中。
        raise CredentialError(message)
