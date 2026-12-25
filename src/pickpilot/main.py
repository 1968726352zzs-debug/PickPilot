"""PickPilot 命令行。这里处理参数和显示，配置校验与文件读写统一交给 ConfigManager。"""

import argparse
import asyncio
import sys
from collections.abc import Iterator, Sequence

from pickpilot.core.config import ConfigManager
from pickpilot.core.exceptions import PickPilotError


def _version_number(text: str) -> int:
    """历史版本从 1 开始，参数写错时直接提示，避免进入回滚流程。"""
    if not text.isdecimal() or int(text) < 1:
        raise argparse.ArgumentTypeError("版本号必须是正整数")
    return int(text)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pickpilot",
        description="不带参数时只检查配置文件，不记录版本。",
    )
    # 默认命令只读。即使首次启动时还没有历史目录，也不需要创建它。
    parser.set_defaults(action="check", pending=False)
    commands = parser.add_subparsers(title="命令")
    config = commands.add_parser("config", help="检查、重新加载、查看历史或回滚配置")
    actions = config.add_subparsers(dest="action", required=True, title="配置操作")

    check = actions.add_parser("check", allow_abbrev=False, help="检查配置，不写入文件")
    check.add_argument(
        "--pending", action="store_true", help="列出尚未定值的完整字段路径，隐藏配置值"
    )
    actions.add_parser("reload", help="重新加载配置并记录版本")
    actions.add_parser("history", help="查看版本、时间、操作和回滚来源")

    # 要求操作者明确指定自己看到的当前版本。这里若自动读取最新版本再传入，
    # 就可能在对方刚刚保存后，仍把旧内容覆盖到对方的新版本上。
    rollback = actions.add_parser("rollback", allow_abbrev=False, help="将历史版本写回配置文件")
    rollback.add_argument("version", type=_version_number, metavar="目标版本号")
    rollback.add_argument(
        "--expect",
        required=True,
        type=_version_number,
        metavar="当前版本号",
        help="填写查看历史时确认的当前版本号，版本变化时停止回滚",
    )
    prompt = commands.add_parser("prompt", help="离线检查提示词版本和变量")
    prompt.set_defaults(action="prompt")
    prompt.add_argument("operation", choices=("check",), help="检查所有任务及角色覆盖")

    db = commands.add_parser("db", help="数据库连接检查、迁移和 SQL 预览")
    db.set_defaults(action="database")
    db.add_argument(
        "operation",
        choices=("check", "sql", "upgrade"),
        help="检查连接、导出 SQL 或显式升级到最新结构",
    )
    trace = commands.add_parser("trace", help="本地调研档案、费用和单轮诊断")
    trace.set_defaults(action="trace")
    traces = trace.add_subparsers(dest="operation", required=True)
    for operation, help_text in (
        ("show", "查看某轮时间线，可按证据编号反查"),
        ("export", "导出某轮的脱敏档案"),
        ("export-case", "按选购编号导出全部版本"),
        ("costs", "查看实付、预估和待核账"),
        ("diagnostics", "为后续调用设置单轮诊断范围"),
    ):
        entry = traces.add_parser(operation, help=help_text, allow_abbrev=False)
        entry.add_argument(
            "identifier", metavar="选购编号" if operation == "export-case" else "调研编号"
        )
        if operation == "show":
            entry.add_argument("--evidence", metavar="证据编号")
        if operation == "diagnostics":
            entry.add_argument("--scope", choices=("off", "model", "tool", "both"), required=True)
            entry.add_argument(
                "--authorize", action="store_true", help="明确同意本轮采集，仍受配置及来源限制"
            )
    return parser


def _pending_paths(value: object, path: str = "") -> Iterator[str]:
    """沿配置层级拼出 YAML 字段路径，如 model.vision_timeout_seconds。"""
    # 只有 YAML 的 null 才表示尚未定值。0 次重试、关闭的开关和空集合都各有含义。
    if value is None:
        yield path
    elif isinstance(value, dict):
        for name, child in value.items():
            yield from _pending_paths(child, f"{path}.{name}" if path else name)
    elif isinstance(value, list | tuple):
        for index, child in enumerate(value):
            yield from _pending_paths(child, f"{path}[{index}]")


def _print_check(manager: ConfigManager, *, show_pending: bool) -> None:
    # by_alias 保留 YAML 里的字段名。只显示校验结果和路径，避免把凭据别名等值写到终端。
    groups = manager.check().model_dump(by_alias=True)
    pending = list(_pending_paths(groups))
    print(f"配置文件：{manager.path}")
    print(f"配置分组：{len(groups)}")
    print(f"尚未定值：{len(pending)}")
    print("配置校验：通过")
    if show_pending:
        for path in pending:
            print(f"  {path}")


def _print_history(manager: ConfigManager) -> None:
    entries = manager.history()
    if not entries:
        print("暂无配置版本。")
        return

    labels = {"load": "加载", "save": "保存", "rollback": "回滚"}
    print("版本号\t时间\t操作\t回滚来源")
    for entry in entries:
        action = labels.get(entry.action, entry.action)
        source = entry.restored_from if entry.restored_from is not None else "-"
        print(f"{entry.version}\t{entry.created_at}\t{action}\t{source}")


def main(argv: Sequence[str] | None = None, *, manager: ConfigManager | None = None) -> int:
    """返回退出码。命令行读取系统参数，单元测试可以传入参数和临时项目的配置管理器。"""
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:
        # argparse 已显示帮助或参数错误。让入口统一返回退出码，方便 Python 调用方处理。
        return exc.code if isinstance(exc.code, int) else 2

    try:
        if manager is None:
            manager = ConfigManager()
        if args.action == "database":
            # 延迟引入数据库组件。仅运行配置命令时不会初始化数据库引擎或连接。
            from pickpilot.core.database.cli import database_command

            asyncio.run(database_command(args.operation, manager))
        elif args.action == "prompt":
            # 只读项目模板，检查时不启动调研、不连接数据库、不读取凭据。
            from pickpilot.core.llm import PromptRegistry

            versions = manager.check().agent.prompt_versions
            registry = PromptRegistry(versions, project_root=manager.path.parent.parent)
            fields = registry.check()
            print(f"公共模板 {versions['common']}")
            if "context" in versions:
                print(f"上下文模板 {versions['context']}")
            for name, variables in fields.items():
                print(f"{name}  {versions[name]}  {', '.join(variables)}")
            print("提示词检查通过")
        elif args.action == "trace":
            from pickpilot.core.observability.cli import trace_command

            asyncio.run(trace_command(args, manager))
        elif args.action == "check":
            _print_check(manager, show_pending=args.pending)
        elif args.action == "reload":
            snapshot = manager.reload()
            print(f"配置已加载，版本号：{snapshot.version}")
        elif args.action == "history":
            _print_history(manager)
        elif args.action == "rollback":
            snapshot = manager.rollback(args.version, expected_version=args.expect)
            print(f"已回滚到版本 {args.version} 的配置，新版本号：{snapshot.version}")
    except PickPilotError as exc:
        # 业务异常只带可公开的定位提示。写入标准错误，脚本可通过退出码判断失败。
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1
    return 0
