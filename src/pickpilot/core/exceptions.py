"""可直接呈现给用户的异常。异常消息里只放排查方法和必要的定位信息。"""


class PickPilotError(Exception):
    """命令行和未来的设置页在各自入口统一处理这类可预期的错误。"""


class ConfigError(PickPilotError):
    """配置读取、校验或保存失败。已有生效版本时，调用方仍可继续使用它。"""


class ConfigConflictError(ConfigError):
    """另一个编辑者改变了文件，必须重新读取后再决定是否覆盖。"""


class CredentialError(PickPilotError):
    """凭据不可用。不能在消息中拼接凭据内容或底层系统的原始报错。"""


class DatabaseError(PickPilotError):
    """连接、事务或结构迁移失败。消息不可包含连接串、SQL 参数或驱动原始错误。"""


class RepositoryError(PickPilotError):
    """选购记录不存在、版本不匹配或数据归属不正确。"""


class TaskError(PickPilotError):
    """任务的依赖、状态、幂等键或租约不满足当前操作的要求。"""


class CacheError(PickPilotError):
    """缓存结果不可读、尚未完成或需要核对调用状态。"""


class StorageError(PickPilotError):
    """文件不在授权范围内、已经过期或无法安全存取。"""


class TraceError(PickPilotError):
    """追踪上下文缺失、交互事件不合法或档案不可用。禁止暴露原始内容。"""


class BillingError(PickPilotError):
    """调用预算或回执存在问题，必须在继续付费前核对账本。"""


class ModelError(PickPilotError):
    """模型输入或上游响应异常。不得在消息中包含提示词、密钥或供应商错误原文。"""


class PromptError(ModelError):
    """模板或变量不符合约定。应修正输入后再请求，避免无意义的自动重试。"""


class ContextError(ModelError):
    """资料无法在预算内安全处理，或中途没有取得完整摘要。不得假装已完成全部分析。"""
