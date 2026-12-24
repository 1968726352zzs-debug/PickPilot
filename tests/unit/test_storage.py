"""只使用临时媒体目录。校验两种故障顺序，提交前写盘失败、撤权后磁盘删除失败。"""

import asyncio
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from pickpilot.core.cache import CacheKey, CacheValue, PersistentCache
from pickpilot.core.database.base import utcnow
from pickpilot.core.exceptions import CacheError, StorageError
from pickpilot.core.repositories import CaseRepository
from pickpilot.core.storage import FileRecord, FileStore, require_active_file
from pickpilot.core.tasks import ResearchTask

pytestmark = pytest.mark.asyncio


@pytest.fixture
def files(sessions, tmp_path):
    return FileStore(sessions, root=tmp_path / "media", retention_days=2)


async def save(store, case_id, **options):
    args = dict(scope="范围甲", content=b"permitted", expires_at=utcnow() + timedelta(days=7))
    return await store.save(case_id, **(args | options))


async def test_dedup_concurrently_and_reopen_with_correct_access(
    files, sessions, tmp_path, case_id, run_id
):
    reopened = FileStore(sessions, root=files.root, retention_days=2)
    file_id, same = await asyncio.gather(
        save(files, case_id, run_id=run_id), save(reopened, case_id, run_id=run_id)
    )
    assert file_id == same
    assert await reopened.read(case_id, file_id=same, scope="范围甲") == b"permitted"
    async with sessions.begin() as session:
        stored = await require_active_file(
            session, case_id=case_id, file_id=file_id, scope="范围甲"
        )
        assert stored.run_id == run_id
        assert stored.expires_at == stored.created_at + timedelta(days=2)
        other_case = (await CaseRepository(session).create("另一选购")).id
    with pytest.raises(StorageError):
        await files.read(case_id, file_id=file_id, scope="范围乙")
    with pytest.raises(StorageError):
        await files.read(other_case, file_id=file_id, scope="范围甲")
    assert not await files.delete(case_id, file_id=file_id, scope="范围乙")
    isolated = await save(files, case_id, scope="范围乙", run_id=run_id)
    assert file_id != isolated
    assert len(list(files.root.glob("*.bin"))) == 2
    # 同一授权重复上传不能借此延长保留期，也不能忽略缩短的许可。
    shorter = utcnow() + timedelta(minutes=10)
    assert await save(files, case_id, expires_at=shorter, run_id=run_id) == file_id
    assert await save(files, case_id, run_id=run_id) == file_id
    async with sessions() as session:
        assert (await session.get(FileRecord, file_id)).expires_at == shorter
    assert await files.revoke(case_id, scope="范围甲") == 1
    assert await files.revoke(case_id, scope="范围甲") == 0
    with pytest.raises(StorageError):
        await save(reopened, case_id)
    with pytest.raises(StorageError):
        await files.read(case_id, file_id=file_id, scope="范围甲")
    assert await files.read(case_id, file_id=isolated, scope="范围乙") == b"permitted"


async def test_file_belongs_to_correct_run_and_task(files, sessions, case_id, run_id):
    async with sessions.begin() as session:
        different = (await CaseRepository(session).create("另一选购")).id
        task = ResearchTask(
            run_id=run_id,
            kind="媒体",
            idempotency_key="处理附件",
            priority=0,
            media=True,
            paid=False,
            retry_safe=True,
        )
        session.add(task)
        await session.flush()
        task_id = task.id
    with pytest.raises(StorageError):
        await save(files, different, run_id=run_id)
    with pytest.raises(StorageError):
        await save(files, case_id, task_id=task_id)
    with pytest.raises(StorageError):
        await save(files, case_id, run_id=run_id, task_id=uuid4())
    assert not list(files.root.glob("*.bin"))
    assert not list(files.root.glob("*.tmp"))
    target = await save(files, case_id, run_id=run_id, task_id=task_id)
    async with sessions() as session:
        assert (await session.get(FileRecord, target)).task_id == task_id


async def test_invalid_input_and_integrity_failure_do_not_return_bytes(
    files, case_id, sessions, tmp_path
):
    with pytest.raises(StorageError):
        FileStore(sessions, root=tmp_path / ".." / "outside", retention_days=2)
    with pytest.raises(StorageError):
        FileStore(sessions, root=tmp_path, retention_days=0)
    for options in (
        {"content": b""},
        {"scope": " "},
        {"expires_at": utcnow().replace(tzinfo=None)},
        {"expires_at": utcnow() - timedelta(seconds=1)},
    ):
        with pytest.raises(StorageError):
            await save(files, case_id, **options)
    target = await save(files, case_id, scope="../../仅作标识")
    body = next(files.root.glob("*.bin"))
    assert body.parent == files.root
    body.write_bytes(b"corrupt")
    with pytest.raises(StorageError, match="校验失败"):
        await files.read(case_id, file_id=target, scope="../../仅作标识")
    with pytest.raises(StorageError):
        await save(files, case_id, scope="../../仅作标识")


async def test_expiry_closes_access_before_maintenance_and_cleans_derived_result(
    files,
    sessions,
    case_id,
    monkeypatch,
):
    limit = utcnow() + timedelta(minutes=1)
    target = await save(files, case_id, expires_at=limit)
    cache = PersistentCache(
        sessions, ttl_seconds=120, price_ttl_seconds=20, wait_seconds=1, poll_seconds=0.01
    )
    params = dict(
        case_id=case_id,
        variant="A 标准版",
        source="附件",
        file_id=target,
        operation="摘要",
        params={},
    )
    key = CacheKey(**params, scope="范围甲")

    async def extract():
        return CacheValue({"关键帧": 2}, utcnow(), limit + timedelta(days=1))

    with pytest.raises(CacheError):
        await cache.get_or_load(CacheKey(**params, scope="范围乙"), extract)
    result = await cache.get_or_load(key, extract)
    assert result.expires_at == limit
    # 恰好到达有效期边界即不可读，不能依赖后台清理任务先运行。
    monkeypatch.setattr("pickpilot.core.storage.access.utcnow", lambda: limit)
    monkeypatch.setattr("pickpilot.core.storage.service.utcnow", lambda: limit)
    monkeypatch.setattr("pickpilot.core.cache.service.utcnow", lambda: limit)
    with pytest.raises(StorageError):
        await files.read(case_id, file_id=target, scope="范围甲")
    assert await cache.get(key) is None
    assert await files.cleanup_expired() == 1
    assert await files.cleanup_expired() == 0
    assert not list(files.root.glob("*.bin"))
    assert not await cache.invalidate(key)
    async with sessions() as session:
        assert (await session.get(FileRecord, target)).deleted_at is not None


async def test_delete_only_one_file_and_retry_after_disk_failure(
    files, sessions, case_id, monkeypatch
):
    target = await save(files, case_id)
    other = await save(files, case_id, content=b"another file")
    original = Path.unlink

    def deny_body_only(path, *args, **kwargs):
        if path.suffix == ".bin":
            raise PermissionError("模拟私密目录")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny_body_only)
        with pytest.raises(StorageError) as exc:
            await files.delete(case_id, file_id=target, scope="范围甲")
        assert "模拟私密目录" not in str(exc.value)
    # 即使文件仍在磁盘，数据库已禁止访问。后续清理只移除失效文件。
    with pytest.raises(StorageError):
        await files.read(case_id, file_id=target, scope="范围甲")
    async with sessions() as session:
        row = await session.get(FileRecord, target)
        assert row.revoked_at is not None and row.deleted_at is None
    assert await files.cleanup_expired() == 1
    assert not await files.delete(case_id, file_id=target, scope="范围甲")
    assert await files.read(case_id, file_id=other, scope="范围甲") == b"another file"


async def test_failed_publish_rolls_back_and_crash_cleanup_keeps_unrelated_files(
    files,
    sessions,
    case_id,
    monkeypatch,
):
    def fail_publish(*args):
        raise OSError("模拟路径")

    with monkeypatch.context() as patch:
        patch.setattr("pickpilot.core.storage.service.os.replace", fail_publish)
        with pytest.raises(StorageError) as exc:
            await save(files, case_id)
        assert "模拟路径" not in str(exc.value)
    async with sessions() as session:
        assert await session.scalar(select(FileRecord.id)) is None
    assert not list(files.root.glob("*.tmp"))
    orphan = files.root / f"pickpilot-{uuid4().hex}.bin"
    partial = files.root / f".pickpilot-{uuid4().hex}.tmp"
    unrelated = files.root / "private.tmp"
    for item in (orphan, partial, unrelated):
        item.write_bytes(b"test")
    await files.cleanup_expired()
    assert not orphan.exists() and not partial.exists()
    assert unrelated.read_bytes() == b"test"


async def test_tampered_paths_never_allow_read_or_delete(files, case_id, tmp_path, monkeypatch):
    target = await save(files, case_id)
    body = next(files.root.glob("*.bin"))
    original = Path.resolve

    def redirect(path, *args, **kwargs):
        # Windows 测试不要求创建系统符号链接的权限。模拟实际解析后跳出了媒体目录。
        if path == body:
            return tmp_path / "outside.bin"
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "resolve", redirect)
        with pytest.raises(StorageError, match="非预期"):
            await files.read(case_id, file_id=target, scope="范围甲")
        with pytest.raises(StorageError, match="非预期"):
            await files.delete(case_id, file_id=target, scope="范围甲")
    assert body.exists()
    assert await files.cleanup_expired() == 1
    assert not body.exists()


async def test_read_rechecks_authorization_after_disk_io(files, case_id, monkeypatch):
    from threading import Event

    from pickpilot.core.storage import service

    target = await save(files, case_id)
    started, finish = Event(), Event()
    original = service._read

    def pause_after_read(*args):
        content = original(*args)
        started.set()
        finish.wait(timeout=5)
        return content

    monkeypatch.setattr(service, "_read", pause_after_read)
    reader = asyncio.create_task(files.read(case_id, file_id=target, scope="范围甲"))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await files.revoke(case_id, scope="范围甲")
    finally:
        finish.set()
    with pytest.raises(StorageError, match="不可用"):
        await reader
