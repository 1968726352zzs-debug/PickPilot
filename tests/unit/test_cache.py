"""离线模拟供应商。每个 loader 的调用次数都能直接代表可能发出的收费请求数。"""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from pickpilot.core.cache import CacheEntry, CacheKey, CacheValue, PersistentCache
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import CacheError
from pickpilot.core.storage import FileStore

pytestmark = pytest.mark.asyncio


def cache(sessions, *, wait=3, ttl=120, price_ttl=20):
    return PersistentCache(
        sessions,
        ttl_seconds=ttl,
        price_ttl_seconds=price_ttl,
        wait_seconds=wait,
        poll_seconds=0.005,
    )


def key(case_id, **changes):
    args = dict(
        case_id=case_id,
        variant="A 标准版",
        source="商城甲",
        scope="范围甲",
        operation="详情",
        params={"页": 1, "筛选": {"地区": "华北", "店铺": "一店"}},
    )
    return CacheKey(**(args | changes))


async def details():
    now = utcnow()
    return CacheValue({"评价": ["短绒地毯可用"]}, now, now + timedelta(hours=1))


async def test_reopen_and_reuse_only_same_case_variant_scope_and_request(sessions, case_id):
    request = key(case_id)
    first = await cache(sessions).get_or_load(request, details)
    assert not first.hit
    first.value["评价"].clear()
    # 重启后的服务从数据库读取。改变键顺序不影响含义，外部修改返回值不影响已入库的快照。
    reopened = cache(sessions)
    equivalent = key(case_id, params={"筛选": {"店铺": "一店", "地区": "华北"}, "页": 1})
    previous = await reopened.get_or_load(equivalent, details)
    assert previous.hit and previous.value["评价"] == ["短绒地毯可用"]
    assert previous.expires_at == previous.observed_at + timedelta(seconds=120)
    for other in [
        key(uuid4()),
        key(case_id, variant="A 加强版"),
        key(case_id, scope="范围乙"),
        key(case_id, source="商城乙"),
        key(case_id, operation="评论"),
        key(case_id, params={"页": 2}),
        key(case_id, is_price=True),
    ]:
        assert await reopened.get(other) is None
    # 主动刷新与局部失效互相独立，同一选购其他资料不受影响。
    refreshed = await reopened.get_or_load(request, details, refresh=True)
    assert not refreshed.hit
    assert await reopened.invalidate(request)
    assert not await reopened.invalidate(request)
    assert await reopened.get(request) is None


async def test_key_and_disabled_cache_reject_invalid_inputs(sessions, case_id):
    for changes in (
        {"scope": " "},
        {"variant": ""},
        {"operation": " "},
        {"params": {1: "不应转换键"}},
        {"params": {"number": float("nan")}},
        {"file_id": "../外部"},
    ):
        with pytest.raises(CacheError):
            key(case_id, **changes)
    for params in ({"wait": 0}, {"ttl": -1}, {"price_ttl": None}):
        with pytest.raises(CacheError):
            cache(sessions, **params)
    request = key(case_id)
    await cache(sessions).get_or_load(request, details)
    disabled = cache(sessions, ttl=0)
    assert await disabled.get(request) is None
    with pytest.raises(CacheError, match="禁用"):
        await disabled.get_or_load(request, details)


async def test_prices_respect_observation_time_promotion_and_new_policy(
    sessions, case_id, monkeypatch
):
    now = utcnow()
    monkeypatch.setattr("pickpilot.core.cache.service.utcnow", lambda: now)
    price_key = key(case_id, is_price=True)
    other = key(case_id)
    service = cache(sessions)
    observed = now - timedelta(seconds=8)

    async def price():
        return CacheValue({"金额": "399.00"}, observed, now + timedelta(seconds=50))

    # 核价后 8 秒才收到应答，报价只剩 12 秒。缩短时效也要立即影响此前的结果。
    result = await service.get_or_load(price_key, price)
    assert result.expires_at == observed + timedelta(seconds=20)
    assert await cache(sessions, price_ttl=8).get(price_key) is None
    assert (await service.get_or_load(other, price)).expires_at == now + timedelta(seconds=50)

    async def coupon():
        return CacheValue({"券后价": "379.00"}, observed, now + timedelta(seconds=3))

    shorter = await service.get_or_load(price_key, coupon, refresh=True)
    assert shorter.expires_at == now + timedelta(seconds=3)
    monkeypatch.setattr("pickpilot.core.cache.service.utcnow", lambda: shorter.expires_at)
    assert await service.get(price_key) is None
    assert await service.cleanup_expired() == 1
    assert await service.get(other) is not None
    with pytest.raises(CacheError, match="过期"):
        await service.get_or_load(price_key, coupon)
    assert await service.get(price_key) is None


async def test_two_workers_share_one_request_and_timeout_never_takes_over(sessions, case_id):
    request = key(case_id)
    entered = asyncio.Event()
    finish = asyncio.Event()
    calls = 0

    async def charged():
        nonlocal calls
        calls += 1
        entered.set()
        if calls == 1:
            await finish.wait()
        return await details()

    leader = asyncio.create_task(cache(sessions).get_or_load(request, charged))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        follower = asyncio.create_task(cache(sessions).get_or_load(request, charged))
        # 强制刷新也不能抢走正在执行的请求。超时仅表示本地没有等到结果。
        with pytest.raises(CacheError, match="超时"):
            await cache(sessions, wait=0.03).get_or_load(request, charged, refresh=True)
    finally:
        finish.set()
    first, second = await asyncio.gather(leader, follower)
    assert calls == 1 and not first.hit and second.hit
    assert first.value == second.value


async def test_simultaneous_misses_share_one_database_reservation(sessions, case_id):
    # 所有服务各自持有独立会话，避免仅在单个 Python 对象内加锁就误通过。
    request = key(case_id)
    results = await asyncio.gather(
        *(cache(sessions).get_or_load(request, details) for _ in range(4))
    )
    assert sum(not item.hit for item in results) == 1


async def test_failed_refresh_discards_old_payload_and_requires_reconciliation(sessions, case_id):
    request = key(case_id)
    service = cache(sessions)
    await service.get_or_load(request, details)
    calls = 0

    async def interrupted():
        nonlocal calls
        calls += 1
        raise TimeoutError("模拟供应商私密报错")

    with pytest.raises(CacheError) as exc:
        await service.get_or_load(request, interrupted, refresh=True)
    assert "私密" not in str(exc.value)
    assert await service.get(request) is None
    assert await service.cleanup_expired() == 0
    with pytest.raises(CacheError, match="回执"):
        await cache(sessions).get_or_load(request, interrupted)
    with pytest.raises(CacheError, match="回执"):
        await service.invalidate(request)
    assert calls == 1
    assert await service.invalidate(request, reconciled=True)
    assert not (await service.get_or_load(request, details)).hit


async def test_cancelled_or_late_worker_cannot_publish_over_new_result(sessions, case_id):
    request = key(case_id)
    service = cache(sessions)
    entered = asyncio.Event()
    finish = asyncio.Event()

    async def slow():
        entered.set()
        await finish.wait()
        return await details()

    pending = asyncio.create_task(service.get_or_load(request, slow))
    await asyncio.wait_for(entered.wait(), timeout=5)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    with pytest.raises(CacheError, match="回执"):
        await service.get_or_load(request, details)
    await service.invalidate(request, reconciled=True)
    entered.clear()
    late = asyncio.create_task(service.get_or_load(request, slow))
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        # 即便外层已核账并重建，旧执行者也不能覆盖新结果。
        await service.invalidate(request, reconciled=True)
        expected = await service.get_or_load(request, details)
    finally:
        finish.set()
    with pytest.raises(CacheError, match="占位"):
        await late
    assert (await service.get(request)).observed_at == expected.observed_at


async def test_revoke_during_load_rejects_late_and_future_calls(sessions, case_id, tmp_path):
    files = FileStore(sessions, root=tmp_path / "media", retention_days=2)
    service = cache(sessions)
    request = key(case_id)
    unaffected = key(case_id, scope="范围乙")
    await service.get_or_load(unaffected, details)
    calls = 0

    async def revoked_during_call():
        nonlocal calls
        calls += 1
        # 在 loader 中另开事务，应能直接撤权，证明外部调用期间没有持有数据库写锁。
        await files.revoke(case_id, scope="范围甲")
        return await details()

    for _ in range(2):
        with pytest.raises(CacheError, match="撤回"):
            await service.get_or_load(request, revoked_during_call)
        assert await service.get(request) is None
        await service.cleanup_expired()
    assert calls == 1
    assert (await service.get(unaffected)).hit


@pytest.mark.parametrize(
    "secret",
    [
        {"X": [{"api_key": "模拟敏感内容"}]},
        {"下载": "https://example.invalid/?signature=模拟敏感内容"},
    ],
)
async def test_private_values_never_reach_cache_or_exception(sessions, case_id, secret):
    request = key(case_id, params={"商户": "模拟敏感内容"})

    async def unsafe():
        now = utcnow()
        return CacheValue(secret, now, now + timedelta(minutes=1))

    assert "模拟敏感内容" not in repr(request) + repr(await unsafe())
    with pytest.raises(CacheError) as exc:
        await cache(sessions).get_or_load(request, unsafe)
    assert "模拟敏感内容" not in str(exc.value)
    async with sessions() as session:
        row = (await session.scalars(select(CacheEntry))).one()
        assert row.payload is None and row.state == "uncertain"
