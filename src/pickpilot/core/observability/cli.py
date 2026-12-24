"""命令行只读已保存的调研结果。只有显式设置诊断范围时才写入档案数据库。"""

import json
from argparse import Namespace
from uuid import UUID

from asyncpg.exceptions import PostgresError  # type: ignore[import-untyped]
from sqlalchemy.exc import SQLAlchemyError

from pickpilot.core.config import ConfigManager
from pickpilot.core.database.engine import open_database
from pickpilot.core.exceptions import TraceError

from .archive import Archive
from .ledger import CostLedger


async def trace_command(args: Namespace, manager: ConfigManager) -> None:
    try:
        target = UUID(args.identifier)
        evidence = UUID(args.evidence) if getattr(args, "evidence", None) else None
    except ValueError:
        raise TraceError("调研、选购及证据编号须为 UUID") from None
    config = manager.check()
    try:
        async with open_database(config) as db:
            archive = Archive(db.sessions, config, project_root=manager.path.parent.parent)
            if args.operation == "show":
                print(await archive.show(target, evidence_id=evidence))
            elif args.operation == "export":
                print(await archive.export(target))
            elif args.operation == "export-case":
                print(await archive.export_case(target))
            elif args.operation == "costs":
                costs = await CostLedger(db.sessions, config.budget).summary(target)
                print(json.dumps(costs, ensure_ascii=False, indent=2))
            elif args.operation == "diagnostics":
                await archive.diagnostics(target, scope=args.scope, authorized=args.authorize)
                print(f"调研 {target} 的诊断范围已设为 {args.scope}")
    except (OSError, SQLAlchemyError, PostgresError):
        # 不返回驱动异常原文，避免异常中的连接信息或 SQL 参数进入控制台。
        raise TraceError("读取或保存调研档案失败，请检查数据库连接、迁移版本和目录权限") from None
