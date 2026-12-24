"""调研事件和单轮诊断。业务事件跟随调用方事务，回滚时不留下虚假的完成记录。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.config import ProjectConfig
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import TraceError

from .models import RunEvent, RunStream
from .privacy import redact
from .tracing import current, span

# 开发者显式提供的结构化摘要才可入档。正文、任意附加字段都不进入普通事件。
_FIELDS = frozenset(
    """
actor name provider model role template_version skill_version rule_version config_version
reason reason_code error_code evidence_ids excluded_ids task_kind parent_task_id dependencies
worker_id attempt_number attempt_status elapsed_ms queue_ms first_token_ms input_tokens
output_tokens receipt_id result_id cache_hit count before_count after_count truncated
decision summary missing scope start_seq status_code media paid retry_count diagnostic_id
tools message_count revision parent_run_id operation amount currency price_version step_id
input_refs output_refs checkpoint_present product_id price_id file_id evidence_id
""".split()
)
_BODY_KEYS = {"messages", "arguments", "result", "response", "content", "tool_calls"}
_LABEL = re.compile(r"[a-z][a-z0-9_.-]*")


def _size(data: Any) -> int:
    return len(json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def _filter(data: Mapping[str, Any] | None, keys: set[str] | frozenset[str]) -> dict[str, Any]:
    return dict(redact({key: val for key, val in (data or {}).items() if key in keys}))


async def _lock(session: AsyncSession, run_id: UUID) -> RunStream:
    """更新专用的流水号行。即使有多个进程，事件顺序和授权检查也在一笔短事务内完成。"""
    dialect = session.get_bind().dialect.name
    insert = pg_insert if dialect == "postgresql" else sqlite_insert
    # SQLite 单测也要先写后读。PostgreSQL 只锁本轮的流，不串行化其他调研。
    await session.execute(
        insert(RunStream)
        .values(run_id=run_id, last_seq=0)
        .on_conflict_do_nothing(index_elements=["run_id"])
    )
    query = select(RunStream).where(RunStream.run_id == run_id).with_for_update()
    return (await session.scalars(query.execution_options(populate_existing=True))).one()


def _permitted(config: ProjectConfig, stream: RunStream, area: str, now: datetime) -> bool:
    return bool(
        area in ("model", "tool")
        and config.logging.diagnostic_body_scope in (area, "both")
        and stream.diagnostic_scope in (area, "both")
        and config.logging.diagnostic_retention_days
        and stream.diagnostic_start is not None
        and stream.diagnostic_until
        and now < stream.diagnostic_until
    )


def _capture(
    config: ProjectConfig | None,
    stream: RunStream,
    kind: str,
    body: Mapping[str, Any] | None,
    allowed: bool,
    now: datetime,
) -> tuple[dict[str, Any] | None, str, datetime | None]:
    if not body:
        return None, "none", None
    if not allowed or config is None or not _permitted(config, stream, kind.split(".")[0], now):
        return None, "omitted", None
    clean = _filter(body, _BODY_KEYS)
    if not clean:
        return None, "omitted", None
    # 整个字段超限就丢弃，避免截断到一半的 JSON 被当成模型完整回复。
    if _size(clean) > config.logging.diagnostic_body_bytes:
        return None, "truncated", None
    return clean, "captured", stream.diagnostic_until


async def append_event(
    session: AsyncSession,
    run_id: UUID,
    kind: str,
    status: str,
    *,
    event_id: UUID | None = None,
    occurred_at: datetime | None = None,
    task_id: UUID | None = None,
    attempt_id: UUID | None = None,
    call_id: UUID | None = None,
    parent_call_id: UUID | None = None,
    details: Mapping[str, Any] | None = None,
    body: Mapping[str, Any] | None = None,
    body_allowed: bool = False,
    config: ProjectConfig | None = None,
) -> RunEvent:
    """同一事件号允许重投，不能挪用到另一轮或改成其他动作。调用方持有事务。"""
    if not isinstance(run_id, UUID) or not all(
        isinstance(s, str) and _LABEL.fullmatch(s) and len(s) <= n
        for s, n in ((kind, 64), (status, 48))
    ):
        raise TraceError("无效的运行编号、事件类型或状态")
    if any(
        value is not None and not isinstance(value, UUID)
        for value in (event_id, task_id, attempt_id, call_id, parent_call_id)
    ):
        raise TraceError("事件及关联编号须为 UUID")
    when = occurred_at or utcnow()
    if not isinstance(when, datetime) or when.utcoffset() is None:
        raise TraceError("事件发生时间须包含时区")
    ctx = current(run_id)
    if ctx and (task_id is None or task_id == ctx.task_id):
        task_id = task_id or ctx.task_id
        attempt_id = attempt_id or ctx.attempt_id
        call_id = call_id or ctx.call_id
    if attempt_id:
        from pickpilot.core.tasks.models import TaskAttempt

        if (
            not task_id
            or await session.scalar(select(TaskAttempt.task_id).where(TaskAttempt.id == attempt_id))
            != task_id
        ):
            raise TraceError("执行尝试与任务不匹配")
    stream = await _lock(session, run_id)
    if event_id is not None:
        old = await session.get(RunEvent, event_id)
        if old:
            if (old.run_id, old.kind, old.status, old.task_id, old.attempt_id, old.call_id) != (
                run_id,
                kind,
                status,
                task_id,
                attempt_id,
                call_id,
            ):
                raise TraceError("事件编号已绑定其他操作")
            return old
    if not ctx:
        with span(run_id, kind, task_id=task_id, attempt_id=attempt_id, call_id=call_id) as local:
            ctx = local
    now = utcnow()
    clean = _filter(details, _FIELDS)
    captured, state, expires = _capture(config, stream, kind, body, body_allowed is True, now)
    stream.last_seq += 1
    row = RunEvent(
        id=event_id or uuid4(),
        run_id=run_id,
        seq=stream.last_seq,
        kind=kind,
        status=status,
        trace_id=ctx.trace_id,
        span_id=ctx.span_id,
        parent_span_id=ctx.parent_span_id,
        task_id=task_id,
        attempt_id=attempt_id,
        call_id=call_id,
        parent_call_id=parent_call_id,
        occurred_at=when,
        recorded_at=now,
        details=clean,
        detail_bytes=_size(clean),
        body=captured,
        body_state=state,
        body_bytes=_size(captured) if captured else 0,
        body_expires_at=expires,
    )
    session.add(row)
    await session.flush()
    return row


def _view(row: RunEvent, stream: RunStream, config: ProjectConfig, now: datetime) -> dict[str, Any]:
    # 不依赖定时清理完成才收回读取权限。旧诊断再次开启后也不可读出上一授权的正文。
    state = row.body_state
    ceiling = config.logging.diagnostic_retention_days
    deadline = row.body_expires_at
    if deadline and ceiling:
        deadline = min(deadline, row.recorded_at + timedelta(days=ceiling))
    if state == "captured" and not (
        ceiling
        and deadline
        and now < deadline
        and row.seq >= (stream.diagnostic_start or 0)
        and _permitted(config, stream, row.kind.split(".")[0], now)
    ):
        state = "expired"
    return {
        "id": str(row.id),
        "seq": row.seq,
        "kind": row.kind,
        "status": row.status,
        "run_id": str(row.run_id),
        "task_id": str(row.task_id) if row.task_id else None,
        "attempt_id": str(row.attempt_id) if row.attempt_id else None,
        "call_id": str(row.call_id) if row.call_id else None,
        "parent_call_id": str(row.parent_call_id) if row.parent_call_id else None,
        "trace_id": row.trace_id,
        "span_id": row.span_id,
        "parent_span_id": row.parent_span_id,
        "occurred_at": row.occurred_at.isoformat(),
        "recorded_at": row.recorded_at.isoformat(),
        "details": _filter(row.details, _FIELDS),
        "body_state": state,
        "body": _filter(row.body, _BODY_KEYS) if state == "captured" else None,
        "body_expires_at": deadline.isoformat() if state == "captured" and deadline else None,
    }


async def timeline(
    session: AsyncSession, run_id: UUID, config: ProjectConfig
) -> list[dict[str, Any]]:
    """只读本地档案。没有采集到的内容绝不向外发起查询补齐。"""
    now = utcnow()
    stream = await session.get(RunStream, run_id, populate_existing=True)
    if stream is None or not config.logging.trace_retention_days:
        return []
    cutoff = now - timedelta(days=config.logging.trace_retention_days)
    rows = await session.scalars(
        select(RunEvent)
        .where(RunEvent.run_id == run_id, RunEvent.recorded_at > cutoff)
        .order_by(RunEvent.seq)
    )
    return [_view(row, stream, config, now) for row in rows]


def _erase(state: str) -> dict[str, Any]:
    return {"body": None, "body_bytes": 0, "body_state": state, "body_expires_at": None}


async def set_diagnostics(
    session: AsyncSession, run_id: UUID, config: ProjectConfig, *, scope: str, authorized: bool
) -> None:
    """授权绑定单轮调研，只覆盖开启之后且来源许可的消息。收回时同步清掉数据库正文。"""
    policy = config.logging
    if scope != "off" and (
        authorized is not True
        or scope not in ("model", "tool", "both")
        or policy.diagnostic_body_scope not in ("both", scope)
        or not policy.diagnostic_retention_days
    ):
        raise TraceError("诊断未获本轮授权，或超出配置允许的范围")
    stream = await _lock(session, run_id)
    await session.execute(
        update(RunEvent)
        .where(RunEvent.run_id == run_id, RunEvent.body_bytes > 0)
        .values(**_erase("revoked"))
    )
    stream.diagnostic_scope = scope
    stream.diagnostic_start = stream.last_seq + 2 if scope != "off" else None
    stream.diagnostic_until = (
        utcnow() + timedelta(days=policy.diagnostic_retention_days or 0) if scope != "off" else None
    )
    await session.flush()
    await append_event(
        session,
        run_id,
        "run.diagnostics",
        "revoked" if scope == "off" else "enabled",
        details={"scope": scope, "start_seq": stream.diagnostic_start},
    )


async def cleanup_events(sessions: async_sessionmaker[AsyncSession], config: ProjectConfig) -> None:
    """按时间和净载荷字节数回收。保留序号分配器与独立的费用凭证。"""
    policy = config.logging
    now = utcnow()
    async with sessions.begin() as session:
        if policy.trace_retention_days:
            await session.execute(
                delete(RunEvent).where(
                    RunEvent.recorded_at <= now - timedelta(days=policy.trace_retention_days)
                )
            )
        expired: ColumnElement[bool] = (RunEvent.body_bytes > 0) & (RunEvent.body_expires_at <= now)
        if policy.diagnostic_retention_days:
            expired = expired | (
                (RunEvent.body_bytes > 0)
                & (RunEvent.recorded_at <= now - timedelta(days=policy.diagnostic_retention_days))
            )
        if policy.diagnostic_body_scope in ("model", "tool"):
            expired = expired | (
                (RunEvent.body_bytes > 0)
                & ~RunEvent.kind.startswith(policy.diagnostic_body_scope + ".")
            )
        if not policy.diagnostic_retention_days or policy.diagnostic_body_scope in ("off", None):
            expired = RunEvent.body_bytes > 0
        await session.execute(update(RunEvent).where(expired).values(**_erase("expired")))
        # 窗口累计从新到旧保留，避免把模型消息正文读入维护进程。
        for column, limit in (
            (RunEvent.detail_bytes, policy.trace_max_mb),
            (RunEvent.body_bytes, policy.diagnostic_max_mb),
        ):
            totals = (
                select(
                    RunEvent.id,
                    func.sum(column)
                    .over(order_by=(RunEvent.recorded_at.desc(), RunEvent.id.desc()))
                    .label("total"),
                )
                .where(column > 0)
                .subquery()
            )
            over = RunEvent.id.in_(
                select(totals.c.id).where(totals.c.total > int(limit * 1_000_000))
            )
            if column is RunEvent.detail_bytes:
                await session.execute(
                    delete(RunEvent).where(over).execution_options(synchronize_session=False)
                )
            else:
                await session.execute(
                    update(RunEvent)
                    .where(over)
                    .values(**_erase("expired"))
                    .execution_options(synchronize_session=False)
                )
