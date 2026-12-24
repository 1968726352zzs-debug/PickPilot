"""集中登记 ORM 表。迁移和测试共用入口，业务代码不依赖具体的建表顺序。"""

from sqlalchemy import MetaData

from pickpilot.core.database.base import Base


def metadata() -> MetaData:
    # 声明式映射在模型第一次导入时才会登记表。显式导入能防止生成迁移时漏掉整组外键。
    from pickpilot.core import models  # noqa: F401
    from pickpilot.core.cache import models as cache_models  # noqa: F401
    from pickpilot.core.observability import ledger_models  # noqa: F401
    from pickpilot.core.storage import models as storage_models  # noqa: F401
    from pickpilot.core.tasks import models as task_models  # noqa: F401

    return Base.metadata
