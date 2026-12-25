"""按调研记录外部调用与费用。先提交预留，再执行网络请求，最后根据真实回执核账。"""

import re
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext
from hashlib import sha256
from typing import Any, Literal
from uuid import UUID

from asyncpg.exceptions import PostgresError  # type: ignore[import-untyped]
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pickpilot.core.config.schema import BudgetConfig
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import BillingError
from pickpilot.core.models import ResearchRun, RunStatus
from pickpilot.core.tasks.contracts import TaskLease
from pickpilot.core.tasks.transitions import active_attempt, record_task

from .ledger_models import CallReceipt


@dataclass(frozen=True)
class Reservation:
    """只有首次成功预留且需要实际调用时，dispatch 才为 True。"""

    receipt_id: UUID
    dispatch: bool
    state: str
    result_ref: UUID | None = None


def _hash(value: str) -> str:
    # 使用业务系统分配的稳定编号进行匹配。引用中可能包含私人数据，账本禁止保存其原文。
    if not isinstance(value, str) or not value.strip() or value.strip() != value or "\x00" in value:
        raise BillingError("调用标识无效")
    try:
        return sha256(value.encode()).hexdigest()
    except UnicodeError:
        raise BillingError("调用标识无法编码") from None


def _money(value: Decimal) -> Decimal:
    # 不接收 float。查询失败时请传 None 表示未知，不允许把负数、NaN 或缺失值视作免费。
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise BillingError("费用须为有限的非负 Decimal")
    return value


def _sum(values: Iterable[Decimal]) -> Decimal:
    # 价目可能精确到极小的小数位。即使调用方改变了 Decimal 上下文也不能无声舍入。
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        try:
            return sum(values, Decimal(0))
        except ArithmeticError:
            raise BillingError("费用精度超出核算范围") from None


def _tokens(value: int | None) -> int | None:
    # 供应商没有返回用量时保留空值，0 仅代表供应商明确返回 0。
    if value is not None and (type(value) is not int or not 0 <= value < 2**63):
        raise BillingError("Token 用量须为非负整数或未知")
    return value


def _known_total(values: list[int | None]) -> int | None:
    if not values or None in values:
        return None
    return sum(v for v in values if v is not None)


def _validate_budget(
    policy: BudgetConfig,
    currency: str,
    pricing_version: str | None,
    estimate: Decimal,
    used: Decimal,
) -> None:
    if (
        not policy.currency
        or currency != policy.currency
        or not policy.pricing_version
        or pricing_version != policy.pricing_version
        or policy.max_cost_per_run is None
        or policy.max_cost_per_call is None
    ):
        raise BillingError("请核对核算币种、价目版本和单次及整轮费用上限")
    # 当前配置模型使用数值类型，先把十进制表示恢复为 Decimal 再做比较。
    if estimate > _money(Decimal(str(policy.max_cost_per_call))):
        raise BillingError("超过单次调用费用上限")
    if _sum((used, estimate)) > _money(Decimal(str(policy.max_cost_per_run))):
        raise BillingError("超过本轮调研费用上限，含待核账预留")


async def _run_status(session: AsyncSession, run_id: UUID, *, lock: bool = False) -> RunStatus:
    if not isinstance(run_id, UUID):
        raise BillingError("请提供有效的调研编号")
    query = select(ResearchRun.status).where(ResearchRun.id == run_id)
    if lock:
        # PostgreSQL 的行锁让同一轮的“检查预算 → 预留”和“核账”串行。
        # SQLite 离线测试没有 FOR UPDATE，通过无变化写入先取得写锁，再读取最新金额。
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(
                update(ResearchRun)
                .where(ResearchRun.id == run_id)
                .values(updated_at=ResearchRun.updated_at)
            )
        query = query.with_for_update()
    status = await session.scalar(query)
    if status is None:
        raise BillingError("找不到该轮调研")
    return status


async def cost_summary(session: AsyncSession, run_id: UUID) -> dict[str, Any]:
    """供档案导出在已有事务内读取。同一供应商回执只算原件，估算与实付不能相加。"""
    await _run_status(session, run_id)
    records = list(await session.scalars(select(CallReceipt).where(CallReceipt.run_id == run_id)))
    sent = [r for r in records if r.state in ("confirmed", "pending")]
    models = [r for r in sent if r.kind == "model"]
    outstanding = [r for r in sent if r.state == "pending"]
    confirmed = [r.amount for r in sent if r.amount is not None]
    return {
        "currency": records[0].currency if records else None,
        "actual": format(_sum(confirmed), "f") if confirmed or not outstanding else None,
        "estimated": format(_sum(r.estimate for r in sent), "f"),
        "pending": len(outstanding),
        "pending_estimate": format(_sum(r.estimate for r in outstanding), "f"),
        "cache_hits": sum(r.state == "cached" for r in records),
        "duplicates": sum(r.state == "duplicate" for r in records),
        "charged_calls": sum(amount > 0 for amount in confirmed),
        "input_tokens": _known_total([r.input_tokens for r in models]),
        "output_tokens": _known_total([r.output_tokens for r in models]),
    }


class CostLedger:
    """以 run_id 为隔离边界。外部请求期间不占用连接，失联的请求保留在待核账列表。"""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        budget: BudgetConfig | Callable[[], BudgetConfig],
    ) -> None:
        self._sessions = sessions
        self._budget = budget

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        try:
            async with self._sessions.begin() as session:
                yield session
        except (OSError, SQLAlchemyError, PostgresError):
            # 提交状态未知，必须按逻辑请求号检查是否已有记录，绝不能重新发起扣费。
            raise BillingError("费用账本不可用，请停止付费操作并核对调用状态") from None

    async def reserve(
        self,
        run_id: UUID,
        *,
        request_id: str,
        provider: str,
        currency: str,
        estimate: Decimal,
        authorized: bool,
        pricing_version: str | None = None,
        cache_hit: bool = False,
        kind: Literal["model", "tool"] = "tool",
        result_ref: UUID | None = None,
        lease: TaskLease | None = None,
    ) -> Reservation:
        """同一请求的重试必须沿用 request_id。调用方须在执行时传入最新的授权结论。"""
        if authorized is not True:
            raise BillingError("本次调用尚未获得授权")
        if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
            raise BillingError("请提供三位大写核算币种代码")
        if type(cache_hit) is not bool or kind not in ("model", "tool"):
            raise BillingError("调用类型或缓存状态无效")
        if result_ref is not None and (not cache_hit or not isinstance(result_ref, UUID)):
            raise BillingError("预留时仅可传递命中缓存的结果编号")
        if _money(estimate) and cache_hit:
            raise BillingError("缓存复用不能再次预留费用")
        logical = _hash(request_id)
        provider_key = _hash(provider)
        version_key = _hash(pricing_version) if pricing_version is not None else None

        async with self._transaction() as session:
            status = await _run_status(session, run_id, lock=True)
            # 后台调用的发送标记和预留一起提交。任一失败都不会留下半张回执，
            # 也不会让租约过期的 Worker 继续向供应商发送。记录内部回执编号，避免保存原始请求。
            task = attempt = None
            if lease is not None:
                if lease.run_id != run_id:
                    raise BillingError("任务租约不属于本轮调研")
                task, attempt, now = await active_attempt(session, lease)
                if estimate and not task.paid:
                    raise BillingError("当前任务未声明付费")
                if task.paid and (
                    attempt.request_id is not None or attempt.receipt_ref is not None
                ):
                    raise BillingError("本次任务已有发送记录")
            previous = await session.scalar(
                select(CallReceipt).where(
                    CallReceipt.run_id == run_id, CallReceipt.request_hash == logical
                )
            )
            if previous is not None:
                if (
                    previous.kind != kind
                    or previous.provider_hash != provider_key
                    or previous.currency != currency
                    or previous.estimate != estimate
                    or previous.pricing_version_hash != version_key
                    or (previous.state == "cached") != cache_hit
                    or (cache_hit and previous.result_ref != result_ref)
                ):
                    raise BillingError("该逻辑请求号已绑定其他调用参数")
                if task and attempt and task.paid:
                    # 共享调用的第二个任务没有再发送，不得伪造第二条供应商请求号。
                    if previous.state == "pending":
                        raise BillingError("共享请求尚未核账，禁止重复发送")
                    attempt.receipt_ref = str(previous.id)
                    await record_task(session, task, "reused", attempt)
                return Reservation(previous.id, False, previous.state, previous.result_ref)

            if status not in (RunStatus.RUNNING, RunStatus.PARTIAL):
                raise BillingError("本轮调研已暂停、停止或完成")
            # 不把不同币种的数值直接相加。若需转换，由上层先按已核实的汇率生成统一核算值。
            unit = await session.scalar(
                select(CallReceipt.currency).where(CallReceipt.run_id == run_id).limit(1)
            )
            if unit is not None and unit != currency:
                raise BillingError("同一轮调研必须使用同一核算币种")
            if estimate > 0:
                # 未核账占用最初的预留额度；已核账只扣实际金额，结算后自动释放差额。
                rows = await session.execute(
                    select(CallReceipt.estimate, CallReceipt.amount).where(
                        CallReceipt.run_id == run_id,
                        CallReceipt.state.in_(("pending", "confirmed")),
                    )
                )
                used = _sum(a if a is not None else e for e, a in rows)
                try:
                    policy = self._budget() if callable(self._budget) else self._budget
                except Exception:
                    raise BillingError("无法确认最新预算，已阻止付费调用") from None
                if not isinstance(policy, BudgetConfig):
                    raise BillingError("无法确认最新预算")
                _validate_budget(policy, currency, pricing_version, estimate, used)

            receipt = CallReceipt(
                run_id=run_id,
                provider_hash=provider_key,
                request_hash=logical,
                pricing_version_hash=version_key,
                currency=currency,
                kind=kind,
                estimate=estimate,
                state="cached" if cache_hit else "pending",
                amount=Decimal(0) if cache_hit else None,
                confirmed_at=utcnow() if cache_hit else None,
                result_ref=result_ref,
            )
            session.add(receipt)
            await session.flush()
            if task and attempt and task.paid and cache_hit:
                attempt.receipt_ref = str(receipt.id)
                await record_task(session, task, "reused", attempt)
            elif task and attempt and task.paid:
                attempt.request_id = str(receipt.id)
                attempt.dispatched_at = now
                await record_task(session, task, "dispatched", attempt)
            return Reservation(receipt.id, not cache_hit, receipt.state, receipt.result_ref)

    async def confirm(
        self,
        run_id: UUID,
        receipt_id: UUID,
        *,
        provider_request_id: str | None,
        amount: Decimal | None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        result_ref: UUID | None = None,
    ) -> CallReceipt:
        """只登记已发生的事实。即使预算收紧或实际费用超过估算，也须允许补回执。"""
        if not isinstance(receipt_id, UUID) or (
            result_ref is not None and not isinstance(result_ref, UUID)
        ):
            raise BillingError("回执或结果编号无效")
        if amount is not None:
            _money(amount)
        _tokens(input_tokens)
        _tokens(output_tokens)
        external = _hash(provider_request_id) if provider_request_id is not None else None
        async with self._transaction() as session:
            await _run_status(session, run_id, lock=True)
            record = await session.scalar(
                select(CallReceipt).where(
                    CallReceipt.run_id == run_id, CallReceipt.id == receipt_id
                )
            )
            if record is None or record.state == "cached":
                raise BillingError("无法核对该轮调研的调用回执")
            for field, value in (
                ("provider_request_hash", external),
                ("result_ref", result_ref),
                ("input_tokens", input_tokens),
                ("output_tokens", output_tokens),
            ):
                old = getattr(record, field)
                if value is not None and old is not None and old != value:
                    raise BillingError("回执与已有记录冲突")
                if value is not None and old is None:
                    setattr(record, field, value)
            # 供应商为同一笔扣费返回多份回执时，保留各自的逻辑请求，只计第一笔。
            original = None
            if record.provider_request_hash is not None:
                # 账单可能先给出金额，后补供应商编号。此时先查原件，再把编号与去重
                # 状态一起落库，避免 ORM 自动刷写临时的两条已确认记录触发唯一约束。
                original = await session.scalar(
                    select(CallReceipt)
                    .execution_options(autoflush=False)
                    .where(
                        CallReceipt.run_id == run_id,
                        CallReceipt.provider_hash == record.provider_hash,
                        CallReceipt.provider_request_hash == record.provider_request_hash,
                        CallReceipt.state == "confirmed",
                        CallReceipt.id != receipt_id,
                    )
                )
            if record.state == "confirmed" and amount is not None and record.amount != amount:
                raise BillingError("回执金额与已结算记录冲突")
            if original:
                recorded = amount if amount is not None else record.amount
                if original.kind != record.kind or (
                    recorded is not None and original.amount != recorded
                ):
                    raise BillingError("供应商回执与已有结算记录冲突")
                # 同一笔调用的后续回执可能补齐 Token。只补空位，已有值不一致时留给核查。
                for field in ("input_tokens", "output_tokens"):
                    known, new = getattr(original, field), getattr(record, field)
                    if known is None:
                        setattr(original, field, new)
                    elif new is not None and new != known:
                        raise BillingError("同一供应商回执的 Token 用量冲突")
                record.duplicate_of = original.id
                record.state = "duplicate"
                record.amount = None
                record.result_ref = record.result_ref or original.result_ref
            elif amount is not None:
                record.state = "confirmed"
                record.amount = amount
            if record.state != "pending" and record.confirmed_at is None:
                record.confirmed_at = utcnow()
            await session.flush()
            session.expunge(record)
            return record

    async def has_request(self, run_id: UUID, request_id: str) -> bool:
        """仅用于跳过重复请求的本地准备工作。并发下是否允许发送仍由 reserve 原子判断。"""
        async with self._transaction() as session:
            existing = await session.scalar(
                select(CallReceipt.id).where(
                    CallReceipt.run_id == run_id, CallReceipt.request_hash == _hash(request_id)
                )
            )
            return existing is not None

    async def pending(self, run_id: UUID) -> list[CallReceipt]:
        async with self._transaction() as session:
            await _run_status(session, run_id)
            records = list(
                await session.scalars(
                    select(CallReceipt)
                    .where(CallReceipt.run_id == run_id, CallReceipt.state == "pending")
                    .order_by(CallReceipt.created_at, CallReceipt.id)
                )
            )
            for record in records:
                session.expunge(record)
            return records

    async def summary(self, run_id: UUID) -> dict[str, Any]:
        async with self._transaction() as session:
            return await cost_summary(session, run_id)

    async def available_budget(
        self,
        run_id: UUID,
        *,
        currency: str,
        pricing_version: str,
        minimum_total: Decimal = Decimal(0),
    ) -> Decimal:
        """只读预览下一次调用的费用上限。实际发送仍须由 reserve 检查授权并加锁预留。"""
        if not isinstance(currency, str) or not re.fullmatch("[A-Z]{3}", currency):
            raise BillingError("请提供三位大写核算币种代码")
        _hash(pricing_version)  # 与预留使用同样的版本标识校验，预览不落回执。
        # summary 已校验调研存在，并在同一份回执中排除了缓存和重复扣费。
        summary = await self.summary(run_id)
        if summary["currency"] is not None and summary["currency"] != currency:
            raise BillingError("同一轮调研必须使用同一核算币种")
        try:
            policy = self._budget() if callable(self._budget) else self._budget
        except Exception:
            raise BillingError("无法确认最新预算") from None
        if not isinstance(policy, BudgetConfig):
            raise BillingError("无法确认最新预算")
        # 用零金额只校验计价依据和限额配置。预算下调至低于实付时，预览应返回零。
        _validate_budget(policy, currency, pricing_version, Decimal(0), Decimal(0))
        call_limit = Decimal(str(policy.max_cost_per_call))
        run_limit = Decimal(str(policy.max_cost_per_run))
        # 尚无实付时 actual 可能为空，所有待核账金额仍按原预留占用。
        actual = Decimal(summary["actual"]) if summary["actual"] is not None else Decimal(0)
        used = _sum((actual, Decimal(summary["pending_estimate"])))
        # 分批至少要完成所有必需批次及一次汇总。已知总额不够时，先于第一批拒绝。
        # 这只是预检，不占用余额。并发消费或后续摘要增加时仍逐次复核。
        if _money(minimum_total) and _sum((used, minimum_total)) > run_limit:
            raise BillingError("整轮余额不足以完成最少批次和汇总，未开始分批")
        if used >= run_limit or call_limit == 0:
            return Decimal(0)
        # copy_negate 保留全部有效位，减法与预留一样禁止静默舍入。
        return min(call_limit, _sum((run_limit, used.copy_negate())))

    async def request_estimate(self, run_id: UUID, request_id: str) -> Decimal | None:
        """按原请求读取预留金额。零元也有回执，仅未找到对应请求时返回 None。"""
        async with self._transaction() as session:
            await _run_status(session, run_id)
            # 重试沿用原估算，避免实付或剩余额度变化导致参数冲突。是否可发送仍由预留判断。
            return await session.scalar(
                select(CallReceipt.estimate).where(
                    CallReceipt.run_id == run_id, CallReceipt.request_hash == _hash(request_id)
                )
            )
