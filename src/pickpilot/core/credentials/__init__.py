"""按配置引用读取系统凭据，外部模块统一使用 CredentialManager。"""

from .manager import CredentialManager

__all__ = ["CredentialManager"]
