"""所有数据由测试构造。用内存桩拦截 Win32 调用，不访问开发机的凭据。"""

import ctypes
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import SecretStr

from pickpilot.core.credentials import CredentialManager
from pickpilot.core.credentials import manager as credentials
from pickpilot.core.exceptions import CredentialError


@pytest.fixture(autouse=True)
def windows_api(monkeypatch: pytest.MonkeyPatch) -> Mock:
    # 在测试调用 get 之前替换 DLL 加载器，即使测试运行在 Windows 也不会读取真实目标。
    api = Mock(spec=["CredReadW", "CredFree"])
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=api), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", Mock(return_value=5), raising=False)
    monkeypatch.setattr(credentials, "sys", SimpleNamespace(platform="win32"))
    return api


def test_only_reads_the_configured_alias_on_demand(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "sys", SimpleNamespace(platform="linux"))
    backend = Mock(side_effect=["  模拟口令  ", "轮换后的模拟口令"])
    aliases = {"everyinfra": "fixture/service"}
    manager = CredentialManager(aliases, backend=backend)
    aliases["everyinfra"] = "other/service"
    backend.assert_not_called()

    secret = manager.get("everyinfra")
    backend.assert_called_once_with("fixture/service")
    assert isinstance(secret, SecretStr)
    assert secret.get_secret_value() == "  模拟口令  "
    assert "模拟口令" not in str(secret)
    assert "模拟口令" not in repr(secret)
    assert manager.get("everyinfra").get_secret_value() == "轮换后的模拟口令"


@pytest.mark.parametrize("alias", [None, "", "  ", "fixture\x00suffix"])
def test_invalid_alias_or_unknown_service_never_calls_backend(alias: str | None) -> None:
    backend = Mock()
    manager = CredentialManager({"everyinfra": alias}, backend=backend)
    with pytest.raises(CredentialError, match="别名"):
        manager.get("everyinfra")
    with pytest.raises(CredentialError, match="未知"):
        manager.get("other/service")
    backend.assert_not_called()


def test_default_backend_rejects_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials, "sys", SimpleNamespace(platform="linux"))
    with pytest.raises(CredentialError, match="Windows"):
        CredentialManager({"everyinfra": "fixture/service"}).get("everyinfra")


def test_backend_failure_cannot_expose_secret_or_exception_chain(
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = Mock(side_effect=RuntimeError("模拟敏感内容"))
    manager = CredentialManager({"everyinfra": "fixture/service"}, backend=backend)
    with pytest.raises(CredentialError, match="读取凭据失败") as error:
        manager.get("everyinfra")
    assert "模拟敏感内容" not in repr(error.value)
    assert "模拟敏感内容" not in caplog.text
    assert error.value.__cause__ is None
    assert error.value.__context__ is None


@pytest.mark.parametrize(("error_code", "message"), [(1168, "找不到"), (5, "访问权限")])
def test_windows_read_failure_has_no_buffer_to_free(
    windows_api: Mock, monkeypatch: pytest.MonkeyPatch, error_code: int, message: str
) -> None:
    windows_api.CredReadW.return_value = False
    monkeypatch.setattr(ctypes, "get_last_error", Mock(return_value=error_code))
    with pytest.raises(CredentialError, match=message):
        CredentialManager({"everyinfra": "fixture/service"}).get("everyinfra")
    windows_api.CredFree.assert_not_called()


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ("模拟🌱".encode("utf-16-le"), None),
        (b"", "内容为空"),
        ("   ".encode("utf-16-le"), "内容为空"),
        (b"\x00\xd8", "读取凭据失败"),  # 缺少配对的 UTF-16 代理项
    ],
)
def test_windows_decodes_exact_bytes_and_always_frees_buffer(
    windows_api: Mock, raw: bytes, error: str | None
) -> None:
    # 有效数据后再放额外字节，确保按 CredentialBlobSize 解码，避免读取相邻内容。
    blob = ctypes.create_string_buffer(raw + b"\xff")
    record = credentials._CredentialW(
        CredentialBlobSize=len(raw), CredentialBlob=ctypes.addressof(blob)
    )

    def read(target: str, kind: int, flags: int, output: ctypes.c_void_p) -> bool:
        # 模拟 CredReadW 的二级指针回填。测试函数在读取和释放期间持有 record 与 blob。
        ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(record)
        return True

    windows_api.CredReadW.side_effect = read
    manager = CredentialManager({"everyinfra": "fixture/service"})
    if error is None:
        assert manager.get("everyinfra").get_secret_value() == "模拟🌱"
    else:
        with pytest.raises(CredentialError, match=error) as exc:
            manager.get("everyinfra")
        assert exc.value.__context__ is None

    assert windows_api.CredReadW.call_args.args[:3] == ("fixture/service", 1, 0)
    windows_api.CredFree.assert_called_once()
    assert ctypes.addressof(windows_api.CredFree.call_args.args[0].contents) == ctypes.addressof(
        record
    )
