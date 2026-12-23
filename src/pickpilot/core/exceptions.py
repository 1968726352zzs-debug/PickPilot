"""可直接呈现给用户的异常。异常消息里只放排查方法和必要的定位信息。"""


class PickPilotError(Exception):
    """命令行和未来的设置页在各自入口统一处理这类可预期的错误。"""


class ConfigError(PickPilotError):
    """配置读取、校验或保存失败。已有生效版本时，调用方仍可继续使用它。"""


class ConfigConflictError(ConfigError):
    """另一个编辑者改变了文件，必须重新读取后再决定是否覆盖。"""


class CredentialError(PickPilotError):
    """凭据不可用。不能在消息中拼接凭据内容或底层系统的原始报错。"""
