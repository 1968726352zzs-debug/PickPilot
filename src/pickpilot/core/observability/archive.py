"""按 run_id 回看本地档案。此路径只查询已落库的事实，绝不重发模型或供应商请求。"""

import asyncio
import json
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.config import ProjectConfig
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import TraceError
from pickpilot.core.models import EvidenceRecord, PriceSnapshot, Product, ResearchRun
from pickpilot.core.storage.models import FileRecord
from pickpilot.core.tasks.models import ResearchTask, TaskAttempt, TaskDependency

from .archive_files import ExportStore, Package
from .events import prompt_cache_summary, set_diagnostics, timeline
from .ledger import cost_summary
from .privacy import redact, safe_text

type Row = dict[str, Any]

# 原始需求、检查点、供应商回执以及附件均不参与拼接。业务表只取允许公开的字段；
# 模型和工具正文另由 timeline 按该轮的有效授权返回，不能借导出绕过开关。
_RESULT = {
    "recommendation",
    "recommended_product",
    "pick",
    "summary",
    "reason",
    "price",
    "gap",
    "price_difference",
    "evidence_ids",
    "limitations",
    "decision",
    "结论",
    "理由",
}
_EVIDENCE = {
    "summary",
    "location",
    "time",
    "timestamp",
    "timecode",
    "conditions",
    "scope",
    "reason",
    "adopted",
    "excluded",
    "exclusion_reason",
    "observation",
    "摘要",
    "排除原因",
}
_FILES = ("revoked", "unavailable", "expired")


def _public(data: Row | None, names: set[str]) -> Row:
    result: Row = {}
    for key, value in (data or {}).items():
        if key in names and isinstance(value, str | int | float | bool):
            result[key] = value
        elif key in names and isinstance(value, list):
            result[key] = [v for v in value if isinstance(v, str)]
    return dict(redact(result))


def _json(value: object) -> str:
    return json.dumps(redact(value), ensure_ascii=False, allow_nan=False)


def _inline(value: object) -> str:
    # 业务文字可能来自互联网。显示为单行代码，避免换行、图片链接或 HTML 生效。
    return chr(96) + _json(value).replace(chr(96), r"\u0060") + chr(96)


def _jsonl(rows: list[Row]) -> str:
    return "".join(_json(row) + "\n" for row in rows)


def _ids(event: Row) -> set[str]:
    details = event.get("details") or {}
    refs = set()
    for name in ("evidence_id", "evidence_ids", "excluded_ids"):
        values = details.get(name)
        if isinstance(values, str):
            refs.add(values)
        elif isinstance(values, list):
            refs.update(str(value) for value in values)
    return refs


def _interactions(events: list[Row]) -> list[Row]:
    # 一次模型请求与其响应、下游工具用同一索引归并；程序直调工具则独立成组。
    grouped: dict[str, Row] = {}
    by_id = {e["call_id"]: e for e in events if e.get("call_id")}
    for e in events:
        if not e["kind"].startswith(("model.", "tool.")):
            continue
        key = e.get("call_id") or e["id"]
        parent = e.get("parent_call_id")
        if (
            e["kind"].startswith("tool.")
            and parent in by_id
            and by_id[parent]["kind"].startswith("model.")
        ):
            key = parent
        record = grouped.setdefault(key, {"call_id": key, "events": []})
        record["events"].append(
            {
                k: e.get(k)
                for k in (
                    "id",
                    "seq",
                    "kind",
                    "status",
                    "call_id",
                    "parent_call_id",
                    "details",
                    "body_state",
                    "body",
                )
            }
        )
    return list(grouped.values())


async def _tasks(session: AsyncSession, run_id: UUID) -> list[Row]:
    # 批量取依赖边和尝试，避免每个任务分别执行两条 SQL。保留失败历史和未决请求的内部定位号。
    deps: dict[UUID, list[str]] = defaultdict(list)
    for edge in await session.scalars(
        select(TaskDependency)
        .where(TaskDependency.run_id == run_id)
        .order_by(TaskDependency.depends_on_id)
    ):
        deps[edge.task_id].append(str(edge.depends_on_id))
    attempts: dict[UUID, list[Row]] = defaultdict(list)
    query = (
        select(TaskAttempt)
        .join(ResearchTask)
        .where(ResearchTask.run_id == run_id)
        .order_by(TaskAttempt.number)
    )
    for a in await session.scalars(query):
        attempts[a.task_id].append(
            {
                "attempt_id": str(a.id),
                "number": a.number,
                "status": a.status.value,
                "error_code": a.error_code,
                "started_at": a.started_at,
                "finished_at": a.finished_at,
                "dispatched_at": a.dispatched_at,
                "reconciled_at": a.reconciled_at,
            }
        )
    rows = await session.scalars(
        select(ResearchTask)
        .where(ResearchTask.run_id == run_id)
        .order_by(ResearchTask.created_at, ResearchTask.id)
    )
    return [
        {
            "task_id": str(t.id),
            "kind": t.kind,
            "status": t.status.value,
            "error_code": t.error_code,
            "parent_task_id": t.parent_task_id,
            "dependencies": deps[t.id],
            "attempts": attempts[t.id],
        }
        for t in rows
    ]


async def _evidence(session: AsyncSession, run: ResearchRun) -> list[Row]:
    # 不读取图片、视频或文件授权标识。缺少来源授权时，即使知道文件 ID 也不能导出附件的摘要。
    query = (
        select(EvidenceRecord, FileRecord, Product, PriceSnapshot)
        .outerjoin(Product, Product.id == EvidenceRecord.product_id)
        .outerjoin(PriceSnapshot, PriceSnapshot.id == EvidenceRecord.price_id)
        .outerjoin(FileRecord, FileRecord.id == EvidenceRecord.file_id)
        .where(EvidenceRecord.run_id == run.id, EvidenceRecord.case_id == run.case_id)
        .order_by(EvidenceRecord.observed_at, EvidenceRecord.id)
    )
    result: list[Row] = []
    for evidence, file, product, quote in await session.execute(query):
        row: Row = {
            "id": str(evidence.id),
            "source_evidence_id": evidence.source_evidence_id,
            "observed_at": evidence.observed_at,
            "product_id": evidence.product_id,
            "price_id": evidence.price_id,
        }
        if evidence.file_id is None:
            row.update(
                source=evidence.source,
                details=_public(evidence.details, _EVIDENCE),
                state="summary",
            )
            # 只展示该条证据指向的历史报价，不带用户的结算条件，也不把旧价格当成现价。
            if product is not None:
                row["product"] = {
                    "name": product.name,
                    "variant": _public(
                        product.details, {"model", "variant", "spec", "型号", "规格"}
                    ),
                }
            if quote is not None:
                row["quote"] = {
                    "amount": quote.amount,
                    "currency": quote.currency,
                    "checked_at": quote.checked_at,
                    "valid_until": quote.valid_until,
                }
        elif file is None or file.case_id != run.case_id or file.deleted_at or file.revoked_at:
            row["state"] = "revoked"
        elif file.expires_at <= utcnow():
            row["state"] = "expired"
        else:
            row["state"] = "reference_only"
        result.append(row)
    return result


def _filter_events(events: list[Row], evidence: list[Row], scope: str | None) -> list[datetime]:
    # 时间线已完成权限校验，发布前再次按当前配置、截止时间和证据状态收紧范围。
    visible = {e["id"] for e in evidence if e["state"] not in _FILES}
    # 响应事件可能省略请求里的证据编号。整次调用一并过滤，防止通过回复获取过期内容。
    blocked_calls = {e["call_id"] for e in events if e.get("call_id") and _ids(e) - visible}
    deadlines = []
    for event in events:
        if _ids(event) - visible or event.get("call_id") in blocked_calls:
            event.update(
                details={"evidence_ids": sorted(_ids(event))}, body=None, body_state="unavailable"
            )
        if event.get("body") is not None:
            kind = event["kind"].split(".", 1)[0]
            date = event.get("body_expires_at")
            expiry = datetime.fromisoformat(date) if date else None
            if (
                event.get("body_state") != "captured"
                or scope not in {"both", kind}
                or kind not in {"model", "tool"}
                or not expiry
                or expiry.utcoffset() is None
                or expiry <= utcnow()
            ):
                event.update(body=None, body_state="unavailable")
            else:
                deadlines.append(expiry)
    return deadlines


def _cache_report(cache: Row) -> list[str]:
    # 统计范围与可见时间线一致。只有一项读写计数时仍能回看该项，但不参与命中率。
    ratio = cache["cache_hit_ratio"]
    percentage = "未知" if ratio is None else f"{ratio:.2%}"
    cached = cache["cached_input_tokens"]
    cached_text = "未知" if cached is None else f"{cached} / {cache['input_tokens']}"
    lines = [
        f"- 命中输入 Token / 已知输入 Token　{cached_text}　命中率 {percentage}",
        f"- 已报告 {cache['known_responses']} 次　用量未知 {cache['unknown_responses']} 次",
    ]
    if "costs_by_currency" not in cache:
        return lines

    def observed(name: str) -> str:
        return "未知" if cache[name] is None else str(cache[name])

    lines.extend(
        [
            f"- 已报告读取 {observed('cache_read_responses')} 次，共 {observed('reported_read_tokens')} Token",
            f"- 已报告写入 {observed('cache_write_responses')} 次，共 {observed('reported_write_tokens')} Token",
            f"- 可估算费用 {cache['known_cost_responses']} 次　费用未知 {cache['unknown_cost_responses']} 次",
        ]
    )
    # 币种来自已校验的三位代码。成本只汇总可核对的请求，不用本地估算覆盖账本实付。
    for currency, group in sorted(cache["costs_by_currency"].items()):
        lines.append(
            f"- {currency}（{group['known_responses']} 次）　估算输入费用 {group['estimated_input_cost']}"
            f"　其中读取 {group['cache_read_cost']}、写入 {group['cache_write_cost']}"
            f"　预计节省 {group['estimated_savings']}"
        )
    return lines


def _report(
    run: ResearchRun,
    events: list[Row],
    costs: Row,
    cache: Row,
    tasks: list[Row],
    evidence: list[Row],
    decision: Row,
    gaps: list[str],
) -> str:
    def metric(key: str) -> str:
        return "未知" if costs.get(key) is None else safe_text(str(costs[key]))

    lines = [
        f"# 调研版本 {run.revision}",
        "",
        f"运行 {run.id} · {run.status.value} · 配置版本 {run.config_version}",
        "",
        "## 购买建议",
        _inline(decision) if decision else "暂无可公开结论",
        "",
        "## 费用与用量",
        f"- 实付 {metric('actual')}　估算 {metric('estimated')}　币种 {metric('currency')}",
        f"- 待核账 {metric('pending')}　整次结果复用 {metric('cache_hits')}　已扣款 {metric('charged_calls')} 次",
        f"- 输入 Token {metric('input_tokens')}　输出 Token {metric('output_tokens')}",
        "",
        "## 模型上下文缓存（可见时间线）",
        *_cache_report(cache),
        "",
        "## 任务和执行记录",
    ]
    for task in tasks:
        lines.append(f"- {task['task_id']}　{_inline(task['kind'])}　{task['status']}")
        if task["error_code"]:
            lines.append(f"  - 错误码 {_inline(task['error_code'])}")
        if task["parent_task_id"]:
            lines.append(f"  - 父任务 {task['parent_task_id']}")
        if task["dependencies"]:
            lines.append("  - 依赖 " + ", ".join(task["dependencies"]))
        for attempt in task["attempts"]:
            lines.append(f"  - 尝试 {attempt['number']}　{_inline(attempt)}")
    lines.extend(["", "## 证据"])
    for row in evidence:
        lines.append(f"- {row['id']}　{row['observed_at']}　{row['state']}")
        for key, title in (
            ("source", "来源"),
            ("source_evidence_id", "复用原证据"),
            ("product", "商品"),
            ("quote", "历史报价"),
            ("details", "观察与取舍"),
        ):
            if row.get(key):
                lines.append(f"  - {title} {_inline(row[key])}")
    lines.extend(["", "## 执行时间线"])
    for e in events:
        fields = {
            k: e[k]
            for k in (
                "task_id",
                "attempt_id",
                "call_id",
                "parent_call_id",
                "details",
                "body_state",
                "body",
            )
            if e.get(k) is not None
        }
        lines.append(
            f"- {e['seq']}　{e['occurred_at']}　{_inline(e['kind'])}　{_inline(e['status'])}　{_inline(fields)}"
        )
    lines.extend(
        ["", "## 回看范围", "仅展示已有记录，不执行原请求。", *[f"- {gap}" for gap in gaps]]
    )
    return "\n".join(lines) + "\n"


async def _render(
    session: AsyncSession,
    run: ResearchRun,
    config: ProjectConfig,
    *,
    evidence_id: UUID | None = None,
) -> tuple[dict[str, str], list[datetime]]:
    events = await timeline(session, run.id, config)
    costs = await cost_summary(session, run.id)
    tasks = await _tasks(session, run.id)
    evidence = await _evidence(session, run)
    deadlines = _filter_events(events, evidence, config.logging.diagnostic_body_scope)
    decision = _public(run.result, _RESULT)
    visible = {row["id"] for row in evidence if row["state"] not in _FILES}
    if _ids({"details": decision}) - visible:
        decision = {}
    if evidence_id is not None:
        evidence = [row for row in evidence if row["id"] == str(evidence_id)]
        if not evidence:
            raise TraceError("本轮调研未找到指定证据")
        # 同一次调用的响应未必重复提供输入的证据编号，回查时保留关联事件。
        calls = {
            e[key]
            for e in events
            if str(evidence_id) in _ids(e)
            for key in ("call_id", "parent_call_id")
            if e.get(key)
        }
        events = [e for e in events if str(evidence_id) in _ids(e) or e.get("call_id") in calls]
    gaps = []
    if evidence_id is None and events and events[0]["seq"] != 1:
        gaps.append("早期事件已清理或未采集")
    if not events:
        gaps.append("没有匹配的事件，历史记录可能尚未采集或已过期")
    if not any(e.get("body") is not None for e in events):
        gaps.append("无已授权的详细交互正文")
    if any(
        e.get("body_state") in {"expired", "unavailable", "revoked", "truncated"} for e in events
    ):
        gaps.append("部分正文不可用或已截断")
    if any(e["state"] in _FILES for e in evidence):
        gaps.append("部分证据已撤权或过期")
    if costs.get("pending") or any(t["status"] == "pending_reconciliation" for t in tasks):
        gaps.append("存在待核账请求，实付金额可能不完整")
    if any(t["status"] == "failed" for t in tasks):
        gaps.append("存在失败任务，详见执行记录")
    # 供应商复用了部分输入计算，本次调用仍计费；单独统计，不与账本的整次复用混用。
    cache = prompt_cache_summary(events)
    report = _report(run, events, costs, cache, tasks, evidence, decision, gaps)
    manifest = {
        "case_id": run.case_id,
        "run_id": run.id,
        "revision": run.revision,
        "config_version": run.config_version,
        "events": len(events),
        "costs": costs,
        "prompt_cache": cache,
        "gaps": gaps,
        "body_from_seq": next((e["seq"] for e in events if e.get("body") is not None), None),
        "offline_view": True,
        "decision": decision,
        "frozen_replay": False,
        "replay_limit": "未提供固定时钟和完整的可回放输入",
        "scope": "local_redacted",
    }
    return {
        "report.md": report,
        "events.jsonl": _jsonl(events),
        "interactions.jsonl": _jsonl(_interactions(events)),
        "evidence.json": _json(evidence),
        "config.redacted.json": _json(run.config_snapshot),
        "manifest.json": _json(manifest),
    }, deadlines


@asynccontextmanager
async def _guard() -> AsyncIterator[None]:
    try:
        yield
    except SQLAlchemyError:
        raise TraceError("读取调研档案失败，请检查数据库连接及迁移版本") from None
    except OSError:
        raise TraceError("访问本地档案失败，请检查目录权限和剩余空间") from None
    except (ValueError, TypeError, KeyError, OverflowError):
        raise TraceError("档案结构或时间不正确，请检查调研记录") from None


async def _io[T](operation: Callable[[], T]) -> T:
    # 线程收到取消信号时仍可能写文件。等写入/清理退出后才能释放包锁，否则撤权会漏删新包。
    task = asyncio.create_task(asyncio.to_thread(operation))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class Archive:
    """档案只读同一数据库快照。所有版本导出完成后再一次发布，避免索引指向半份数据。"""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        config: ProjectConfig | Callable[[], ProjectConfig],
        *,
        project_root: Path,
    ) -> None:
        self._sessions = sessions
        self._policy = config
        self._root = project_root

    @property
    def _config(self) -> ProjectConfig:
        # 每次回看和导出都重新检查当前授权上限，不让已打开的服务沿用旧权限。
        return self._policy() if callable(self._policy) else self._policy

    @asynccontextmanager
    async def _snapshot(self) -> AsyncIterator[AsyncSession]:
        async with self._sessions.begin() as session:
            # PostgreSQL 默认逐句读已提交数据。固定快照，防止并发完成时把旧事件和新费用拼在一起。
            if session.get_bind().dialect.name == "postgresql":
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
            yield session

    async def diagnostics(self, run_id: UUID, *, scope: str, authorized: bool = False) -> None:
        """先提交授权变更再清除旧导出包，磁盘故障不能使数据库中已撤销的正文重新可读。"""
        async with _guard(), self._sessions.begin() as session:
            if await session.get(ResearchRun, run_id) is None:
                raise TraceError("找不到该轮调研")
            await set_diagnostics(session, run_id, self._config, scope=scope, authorized=authorized)
        try:
            await self.purge_run(run_id)
        except TraceError:
            raise TraceError("诊断范围已更新，旧导出包清理失败，请检查本地目录后重试清理") from None

    async def show(self, run_id: UUID, *, evidence_id: UUID | None = None) -> str:
        async with _guard(), self._snapshot() as session:
            run = await session.get(ResearchRun, run_id)
            if not run:
                raise TraceError("找不到该轮调研")
            files, deadlines = await _render(session, run, self._config, evidence_id=evidence_id)
            if deadlines and min(deadlines) <= utcnow():
                raise TraceError("回看时授权已过期，请重试")
            return files["report.md"]

    async def export(self, run_id: UUID) -> Path:
        return await self._export(run_id, whole_case=False)

    async def export_case(self, case_id: UUID) -> Path:
        return await self._export(case_id, whole_case=True)

    async def _export(self, target: UUID, *, whole_case: bool) -> Path:
        store = ExportStore(self._root, self._config)
        async with _guard(), store.lock():
            async with self._snapshot() as session:
                field = ResearchRun.case_id if whole_case else ResearchRun.id
                runs = list(
                    await session.scalars(
                        select(ResearchRun).where(field == target).order_by(ResearchRun.revision)
                    )
                )
                if not runs:
                    raise TraceError("没有可导出的调研版本")
                package = Package(runs[0].case_id, utcnow() + store.retention)
                folder = Path(str(package.case_id))
                index = ["# 选购调研版本", "", f"选购 {package.case_id}", ""]
                previous: Row | None = None
                for run in runs:
                    files, deadlines = await _render(session, run, self._config)
                    if deadlines:
                        package.expires_at = min(package.expires_at, min(deadlines))
                    subdir = package.add(run.revision, run.id, files)
                    if whole_case:
                        decision = json.loads(files["manifest.json"])["decision"]
                        diff = (
                            "首轮"
                            if previous is None
                            else ("公开结论有变" if previous != decision else "公开结论相同")
                        )
                        index.append(
                            f"- [版本 {run.revision}]({run.revision}/{run.id}/report.md)　"
                            f"{run.status.value}　配置版本 {run.config_version}　{diff}"
                        )
                        if previous is not None:
                            for field in sorted(previous.keys() | decision.keys()):
                                if previous.get(field) != decision.get(field):
                                    index.append(
                                        f"  - {field}　{_inline(previous.get(field, '未记录'))} → "
                                        f"{_inline(decision.get(field, '未记录'))}"
                                    )
                        previous = decision
                    else:
                        folder = subdir
                if whole_case:
                    package.files[folder / "index.md"] = "\n".join(index) + "\n"
            return await _io(lambda: store.publish(package)) / folder

    async def cleanup_expired(self) -> int:
        """仅回收受管导出包，数据库中的保留策略由事件服务单独处理。"""
        store = ExportStore(self._root, self._config)
        async with _guard(), store.lock():
            count, _ = await _io(store.cleanup)
            return count

    async def purge_run(self, run_id: UUID) -> None:
        # 整份选购包中可能有跨版本摘要。撤权按包删除，保留用户另存的笔记等非档案文件。
        store = ExportStore(self._root, self._config)
        async with _guard(), store.lock():
            await _io(lambda: store.cleanup(run_id))
