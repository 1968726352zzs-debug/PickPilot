"""通过临时 SQLite 验证预算预留与回执恢复，全程不查询真实供应商。"""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from pickpilot.core.exceptions import BillingError
from pickpilot.core.observability.ledger import CallReceipt, CostLedger, cost_summary
from pickpilot.core.repositories import RunRepository

pytestmark = pytest.mark.asyncio


@pytest.fixture
def policy(config_snapshot):
    budget = config_snapshot.config.budget
    budget.currency = "CNY"
    budget.pricing_version = "fixture-price"
    budget.max_cost_per_run = 0.3
    budget.max_cost_per_call = 0.2
    return budget


@pytest.fixture
def ledger(sessions, policy):
    return CostLedger(sessions, lambda: policy)


def request(key, **options):
    return (
        dict(
            provider="fixture",
            request_id=key,
            currency="CNY",
            estimate=Decimal("0.1"),
            authorized=True,
            pricing_version="fixture-price",
        )
        | options
    )


async def test_reservation_survives_restart_and_is_reused(ledger, sessions, policy, run_id):
    # 模拟发送前后掉电：没有回执时不能根据错误猜测“未扣费”，也不能重新派发。
    spec = request("logical-1", kind="model")
    first = await ledger.reserve(run_id, **spec)
    assert first.dispatch and first.state == "pending"
    fresh = CostLedger(sessions, policy)
    assert [r.id for r in await fresh.pending(run_id)] == [first.receipt_id]
    assert not (await fresh.reserve(run_id, **spec)).dispatch
    await fresh.confirm(run_id, first.receipt_id, provider_request_id="vendor-1", amount=None)
    summary = await fresh.summary(run_id)
    assert summary["actual"] is None
    assert summary["pending"] == 1
    assert summary["pending_estimate"] == "0.1"
    result_id = uuid4()
    confirmation = dict(
        provider_request_id="vendor-1",
        amount=Decimal("0.075"),
        result_ref=result_id,
        input_tokens=12,
    )
    await fresh.confirm(run_id, first.receipt_id, **confirmation)
    await fresh.confirm(run_id, first.receipt_id, **confirmation)
    replay = await ledger.reserve(run_id, **spec)
    assert not replay.dispatch and replay.result_ref == result_id
    assert await ledger.pending(run_id) == []
    async with sessions.begin() as session:
        summary = await cost_summary(session, run_id)
    assert summary["charged_calls"] == 1
    assert summary["actual"] == "0.075" and summary["estimated"] == "0.1"
    assert summary["input_tokens"] == 12 and summary["output_tokens"] is None


async def test_concurrent_identical_requests_only_one_dispatch(ledger, run_id):
    reservations = await asyncio.gather(
        *(ledger.reserve(run_id, **request("same")) for _ in range(4))
    )
    assert len({row.receipt_id for row in reservations}) == 1
    assert sum(row.dispatch for row in reservations) == 1
    with pytest.raises(BillingError, match="绑定"):
        await ledger.reserve(run_id, **request("same", provider="other"))
    with pytest.raises(BillingError, match="授权"):
        await ledger.reserve(run_id, **request("same", authorized=False))


async def test_concurrent_distinct_requests_cannot_spend_twice(ledger, policy, run_id):
    # 0.1 + 0.2 必须刚好用尽 0.3 的预算，最后一个名额只允许一个竞争者取得。
    base = await ledger.reserve(run_id, **request("base"))
    attempts = await asyncio.gather(
        *(ledger.reserve(run_id, **request(key, estimate=Decimal("0.2"))) for key in ("A", "B")),
        return_exceptions=True,
    )
    assert sum(isinstance(item, BillingError) for item in attempts) == 1
    assert len(await ledger.pending(run_id)) == 2
    policy.max_cost_per_run = 0
    await ledger.confirm(run_id, base.receipt_id, provider_request_id=None, amount=Decimal("0"))
    with pytest.raises(BillingError, match="本轮"):
        await ledger.reserve(run_id, **request("C"))
    policy.max_cost_per_run = 0.3
    assert (await ledger.reserve(run_id, **request("C"))).dispatch


async def test_two_logical_calls_share_provider_receipt(ledger, run_id):
    a = await ledger.reserve(run_id, **request("A"))
    b = await ledger.reserve(run_id, **request("B"))
    args = dict(provider_request_id="shared", amount=Decimal("0.012345678901234567"))
    receipts = await asyncio.gather(*(ledger.confirm(run_id, r.receipt_id, **args) for r in (a, b)))
    original = next(r for r in receipts if r.state == "confirmed")
    duplicate = next(r for r in receipts if r.state == "duplicate")
    assert duplicate.duplicate_of == original.id
    await ledger.confirm(run_id, duplicate.id, **args)
    summary = await ledger.summary(run_id)
    assert summary["actual"] == "0.012345678901234567" and summary["duplicates"] == 1
    assert summary["charged_calls"] == 1
    with pytest.raises(BillingError, match="冲突"):
        await ledger.confirm(
            run_id, duplicate.id, provider_request_id="shared", amount=Decimal("2")
        )
    # 不同供应商使用相同编号，仍分别核算。
    other = await ledger.reserve(run_id, **request("C", provider="another"))
    await ledger.confirm(run_id, other.receipt_id, **args)
    assert (await ledger.summary(run_id))["charged_calls"] == 2


async def test_run_isolation_and_reject_conflicting_receipts(
    ledger, sessions, run_id, case_id, config_snapshot
):
    async with sessions.begin() as session:
        other = await RunRepository(session).create(case_id, inputs={}, config=config_snapshot)
    charge = await ledger.reserve(run_id, **request("A"))
    args = dict(provider_request_id="vendor", amount=Decimal("0.2"))
    with pytest.raises(BillingError, match="回执"):
        await ledger.confirm(other.id, charge.receipt_id, **args)
    assert not await ledger.pending(other.id)
    assert (await ledger.reserve(other.id, **request("A"))).dispatch
    await ledger.confirm(run_id, charge.receipt_id, **args)
    for field, value in (("provider_request_id", "unexpected"), ("amount", Decimal("0.1"))):
        with pytest.raises(BillingError, match="冲突"):
            await ledger.confirm(run_id, charge.receipt_id, **(args | {field: value}))
    assert (await ledger.summary(run_id))["actual"] == "0.2"


async def test_free_and_cached_do_not_require_paid_budget(ledger, policy, run_id):
    policy.max_cost_per_run = None
    policy.currency = None
    policy.pricing_version = None
    ref = uuid4()
    options = dict(pricing_version=None, estimate=Decimal(0))
    cached = await ledger.reserve(
        run_id, **request("hit", cache_hit=True, result_ref=ref, **options)
    )
    assert not cached.dispatch and cached.state == "cached" and cached.result_ref == ref
    free = await ledger.reserve(run_id, **request("free", **options))
    assert free.dispatch
    await ledger.confirm(run_id, free.receipt_id, provider_request_id=None, amount=Decimal("0"))
    result = await ledger.summary(run_id)
    assert result["cache_hits"] == 1 and result["charged_calls"] == 0 and result["actual"] == "0"
    with pytest.raises(BillingError):
        await ledger.reserve(run_id, **request("paid"))
    with pytest.raises(BillingError):
        await ledger.confirm(
            run_id, cached.receipt_id, provider_request_id=None, amount=Decimal("0.2")
        )


@pytest.mark.parametrize(
    "change",
    [
        {"estimate": 0.1},
        {"estimate": Decimal("NaN")},
        {"estimate": Decimal("-1")},
        {"estimate": Decimal("0.2000000000000000001")},
        {"authorized": False},
        {"authorized": 1},
        {"currency": "USD"},
        {"currency": "CNY?"},
        {"pricing_version": None},
        {"pricing_version": "old"},
        {"cache_hit": True},
        {"request_id": ""},
        {"kind": "unknown"},
    ],
)
async def test_rejected_before_dispatch(ledger, run_id, change):
    with pytest.raises(BillingError):
        await ledger.reserve(run_id, **(request("invalid") | change))
    assert await ledger.pending(run_id) == []


async def test_sensitive_identifiers_never_reach_ledger(ledger, run_id, sessions):
    secret = "fixture-private-identifier"
    item = await ledger.reserve(run_id, **request(secret, provider=secret, kind="model"))
    with pytest.raises(BillingError) as error:
        await ledger.confirm(
            run_id,
            item.receipt_id,
            provider_request_id=secret,
            amount=Decimal("0"),
            input_tokens=True,
        )
    assert secret not in str(error.value)
    await ledger.confirm(
        run_id, item.receipt_id, provider_request_id=secret, amount=Decimal("0"), input_tokens=0
    )
    async with sessions() as session:
        row = (await session.execute(select(CallReceipt.__table__))).one()
        assert secret not in str(row)
    assert (await ledger.summary(run_id))["input_tokens"] == 0


async def test_ledger_failure_hides_driver_details(ledger, sessions, run_id, monkeypatch):
    def fail():
        raise OperationalError("fixture-private-query", {}, OSError("fixture-private-key"))

    monkeypatch.setattr(sessions, "begin", fail)
    with pytest.raises(BillingError, match="停止付费") as error:
        await ledger.reserve(run_id, **request("A"))
    assert "fixture-private" not in str(error.value)


async def test_provider_id_arrives_after_cost(ledger, run_id):
    # 初次核账只有金额。拿到供应商的最终账单后，补填编号，两个逻辑调用归为一次扣费。
    a = await ledger.reserve(run_id, **request("A", kind="model"))
    b = await ledger.reserve(run_id, **request("B", kind="model"))
    await ledger.confirm(run_id, a.receipt_id, provider_request_id="same", amount=Decimal("0.1"))
    await ledger.confirm(
        run_id, b.receipt_id, provider_request_id=None, amount=Decimal("0.1"), input_tokens=12
    )
    assert (await ledger.summary(run_id))["charged_calls"] == 2
    merged = await ledger.confirm(run_id, b.receipt_id, provider_request_id="same", amount=None)
    assert merged.duplicate_of == a.receipt_id
    summary = await ledger.summary(run_id)
    assert summary["charged_calls"] == 1 and summary["input_tokens"] == 12
    conflict = await ledger.reserve(run_id, **request("C", kind="model"))
    await ledger.confirm(
        run_id, conflict.receipt_id, provider_request_id=None, amount=Decimal("0.05")
    )
    with pytest.raises(BillingError, match="冲突"):
        await ledger.confirm(run_id, conflict.receipt_id, provider_request_id="same", amount=None)
    assert (await ledger.summary(run_id))["actual"] == "0.15"
