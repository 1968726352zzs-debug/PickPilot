"""隔离 SQLite 中的预算预览与请求重放，不访问供应商。"""

from decimal import Decimal
from uuid import uuid4

import pytest

from pickpilot.core.config.schema import BudgetConfig
from pickpilot.core.exceptions import BillingError
from pickpilot.core.observability.ledger import CostLedger
from pickpilot.core.repositories import RunRepository

pytestmark = pytest.mark.asyncio
PRICE = {"currency": "CNY", "pricing_version": "fixture-price"}


@pytest.fixture
def policy():
    return BudgetConfig(
        **PRICE, max_cost_per_run=0.3, max_cost_per_call=0.2, exchange_rate_source=None
    )


@pytest.fixture
def ledger(sessions, policy):
    return CostLedger(sessions, lambda: policy)


def request(key, amount, **options):
    return (
        dict(request_id=key, provider="fixture", estimate=Decimal(amount), authorized=True, **PRICE)
        | options
    )


async def test_preview_counts_actual_and_pending_once(ledger, run_id):
    assert await ledger.available_budget(run_id, **PRICE) == Decimal("0.2")
    original = await ledger.reserve(run_id, **request("model", "0.2", kind="model"))
    assert await ledger.available_budget(run_id, **PRICE) == Decimal("0.1")
    duplicate = await ledger.reserve(run_id, **request("copy", "0.05", kind="model"))
    await ledger.reserve(run_id, **request("tool", "0.05"))
    assert await ledger.available_budget(run_id, **PRICE) == Decimal(0)

    # 同一扣费多份回执只计一笔实付。另一个工具尚未核账，仍占用 0.05。
    for receipt in (original, duplicate):
        await ledger.confirm(
            run_id,
            receipt.receipt_id,
            provider_request_id="vendor",
            amount=Decimal("0.145123456789012345"),
        )
    await ledger.reserve(run_id, **request("cached", "0", cache_hit=True))
    before = await ledger.summary(run_id)
    available = await ledger.available_budget(run_id, **PRICE)
    assert available == Decimal("0.104876543210987655")
    assert await ledger.summary(run_id) == before
    # 预览不占额度，下一笔刚好可按该金额预留。
    assert (await ledger.reserve(run_id, **request("last", available))).dispatch
    assert await ledger.available_budget(run_id, **PRICE) == Decimal(0)


async def test_preview_uses_live_limits_without_granting_approval(sessions, policy, run_id):
    current = policy
    ledger = CostLedger(sessions, lambda: current)
    assert await ledger.available_budget(run_id, **PRICE) == Decimal("0.2")
    with pytest.raises(BillingError, match="授权"):
        await ledger.reserve(run_id, **request("denied", "0.1", authorized=False))

    # 整份配置可以热更新。预览不能缓存旧值，也不能把 0 当作未配置。
    current = policy.model_copy(update={"max_cost_per_call": 0})
    assert await ledger.available_budget(run_id, **PRICE) == Decimal(0)
    current = policy.model_copy(update={"max_cost_per_call": 0.05})
    assert await ledger.available_budget(run_id, **PRICE) == Decimal("0.05")
    current = policy.model_copy(update={"max_cost_per_run": None})
    with pytest.raises(BillingError, match="上限"):
        await ledger.available_budget(run_id, **PRICE)


async def test_request_estimate_survives_overspend_and_is_run_scoped(
    ledger, sessions, run_id, case_id, config_snapshot, policy
):
    async with sessions.begin() as session:
        other = await RunRepository(session).create(case_id, inputs={}, config=config_snapshot)
    assert await ledger.request_estimate(run_id, "model") is None
    spec = request("model", "0.2", kind="model")
    first = await ledger.reserve(run_id, **spec)
    assert await ledger.request_estimate(run_id, "model") == Decimal("0.2")
    await ledger.confirm(run_id, first.receipt_id, provider_request_id=None, amount=Decimal("0.4"))
    assert await ledger.available_budget(run_id, **PRICE) == Decimal(0)
    assert await ledger.available_budget(other.id, **PRICE) == Decimal("0.2")
    assert await ledger.request_estimate(other.id, "model") is None
    await ledger.reserve(other.id, **request("model", "0", cache_hit=True))
    assert await ledger.request_estimate(other.id, "model") == Decimal(0)

    # 预算耗尽时重试仍依据原预留核对身份。已确认请求不会重新派发。
    fresh = CostLedger(sessions, policy)
    estimate = await fresh.request_estimate(run_id, "model")
    assert estimate == Decimal("0.2")
    replay = await fresh.reserve(run_id, **(spec | {"estimate": estimate}))
    assert not replay.dispatch and replay.receipt_id == first.receipt_id


@pytest.mark.parametrize(
    "change",
    [{"currency": "cny"}, {"currency": "USD"}, {"pricing_version": "old"}, {"pricing_version": ""}],
)
async def test_preview_rejects_invalid_or_stale_pricing(ledger, run_id, change):
    with pytest.raises(BillingError):
        await ledger.available_budget(run_id, **(PRICE | change))


async def test_existing_currency_and_missing_run_are_checked(ledger, run_id, policy):
    await ledger.reserve(run_id, **request("free", "0", cache_hit=True))
    policy.currency = "USD"
    with pytest.raises(BillingError, match="同一核算币种"):
        await ledger.available_budget(
            run_id, currency="USD", pricing_version=PRICE["pricing_version"]
        )
    with pytest.raises(BillingError, match="找不到"):
        await ledger.available_budget(uuid4(), **PRICE)
    with pytest.raises(BillingError, match="找不到"):
        await ledger.request_estimate(uuid4(), "free")


async def test_unavailable_policy_hides_details_but_does_not_block_lookup(sessions, run_id):
    def unavailable():
        raise OSError("fixture-private")

    ledger = CostLedger(sessions, unavailable)
    with pytest.raises(BillingError, match="最新预算") as error:
        await ledger.available_budget(run_id, **PRICE)
    assert "fixture-private" not in str(error.value)
    assert await ledger.request_estimate(run_id, "missing") is None
