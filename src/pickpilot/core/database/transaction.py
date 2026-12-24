"""把一次业务操作中的多张表写入绑定到同一事务。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from asyncpg.exceptions import PostgresError  # type: ignore[import-untyped]
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.exceptions import DatabaseError, RepositoryError
from pickpilot.core.repositories import (
    CaseRepository,
    EvidenceRepository,
    PriceRepository,
    ProductRepository,
    RunRepository,
)


class UnitOfWork:
    """所有仓储共用一个 session。仓储可以 flush 获取主键，只有最外层负责提交。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.cases = CaseRepository(session)
        self.runs = RunRepository(session)
        self.products = ProductRepository(session)
        self.prices = PriceRepository(session)
        self.evidence = EvidenceRepository(session)


@asynccontextmanager
async def transaction(sessions: async_sessionmaker[AsyncSession]) -> AsyncIterator[UnitOfWork]:
    """正常离开时提交，出现业务错误、数据库错误或协程取消时回滚并关闭会话。

    事务中只做必要的数据库操作。远程查价、视频分析等耗时操作要交给队列，
    防止等待网络时长期占用连接或阻塞其他任务。
    """
    try:
        async with sessions.begin() as session:
            yield UnitOfWork(session)
    except IntegrityError:
        raise RepositoryError("违反唯一性或关联约束，请检查重复记录和所属选购版本") from None
    except (OSError, PostgresError, SQLAlchemyError):
        # 提交时断线可能意味着“服务器已提交但响应丢失”，绝不能在这里自动重放整笔事务。
        raise DatabaseError("数据库事务未正常结束，请根据业务编号核对操作结果") from None
