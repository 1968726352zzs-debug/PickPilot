"""M02 与 M01 的交界处。离线检查连接参数、异常脱敏、迁移入口和完整的本地任务。"""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from asyncpg.exceptions import InvalidPasswordError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from pickpilot.core.config import ConfigManager, ConfigSnapshot, ProjectConfig
from pickpilot.core.credentials import CredentialManager
from pickpilot.core.database.engine import Database, make_engine, open_database
from pickpilot.core.database.registry import metadata
from pickpilot.core.exceptions import ConfigError, DatabaseError, RepositoryError, StorageError
from pickpilot.core.models import ShoppingCase
from pickpilot.core.services import ResearchServices
from pickpilot.core.tasks import TaskSpec, TaskStatus
from pickpilot.main import main


@pytest.mark.parametrize(
    ("group", "settings", "field"),
    [
        ("runtime", {"lease_seconds": 5, "heartbeat_seconds": 5}, "heartbeat_seconds"),
        ("runtime", {"retry_base_seconds": 10, "retry_max_seconds": 1}, "retry_max_seconds"),
        ("runtime", {"poll_seconds": 0}, "poll_seconds"),
        ("storage", {"cleanup_interval_seconds": 0}, "cleanup_interval_seconds"),
        ("storage", {"db_pool_size": 0}, "db_pool_size"),
        ("storage", {"db_timeout_seconds": -1}, "db_timeout_seconds"),
    ],
)
def test_bad_settings_fail_before_startup(config_snapshot, group, settings, field):
    data = config_snapshot.config.model_dump()
    data[group].update(settings)
    with pytest.raises(ValidationError) as exc:
        ProjectConfig.model_validate(data)
    assert (group, field) in {err["loc"] for err in exc.value.errors()}


def test_missing_pool_size_skips_credentials(config_snapshot):
    config = config_snapshot.config
    config.credential_refs.database = "fixture"
    config.storage.db_pool_size = None
    backend = Mock()
    with pytest.raises(ConfigError, match="db_pool_size"):
        make_engine(config, CredentialManager({"database": "fixture"}, backend=backend))
    backend.assert_not_called()


@pytest.mark.parametrize(
    "value",
    [
        "PRIVATE",
        "mysql://user:PRIVATE@localhost/db",
        "postgresql://user:PRIVATE@localhost:invalid/db",
    ],
)
def test_invalid_url_never_appears_in_error(config_snapshot, value):
    config = config_snapshot.config
    config.credential_refs.database = "fixture"
    manager = CredentialManager({"database": "fixture"}, backend=lambda _: value)
    with pytest.raises(DatabaseError, match="凭据格式") as exc:
        make_engine(config, manager)
    assert "PRIVATE" not in str(exc.value)
    assert exc.value.__context__ is None


@pytest.mark.asyncio
async def test_creating_pool_does_not_connect_or_expose_password(config_snapshot):
    # 只创建引擎，未取出连接。虚构的凭据不会发送到任何主机。
    config = config_snapshot.config
    config.credential_refs.database = "fixture"
    backend = Mock(return_value="postgresql://user:PRIVATE@localhost:5432/fixture")
    manager = CredentialManager({"database": "fixture"}, backend=backend)
    async with open_database(config, manager) as db:
        assert db.engine.url.drivername == "postgresql+asyncpg"
        assert db.engine.sync_engine.hide_parameters
        assert "PRIVATE" not in repr(db.engine.url)
    backend.assert_called_once_with("fixture")


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("PRIVATE"), InvalidPasswordError("PRIVATE")])
async def test_login_errors_have_safe_messages(error):
    # 密码不对时，驱动可能在 SQLAlchemy 建立连接之前直接抛错。
    engine = Mock()
    engine.connect.side_effect = error
    with pytest.raises(DatabaseError, match="健康检查") as exc:
        await Database(engine).check()
    assert "PRIVATE" not in str(exc.value)
    assert exc.value.__suppress_context__


def test_sql_preview_works_without_user_config_or_credentials(tmp_path: Path, capsys):
    assert main(["db", "sql"], manager=ConfigManager(project_root=tmp_path)) == 0
    sql = capsys.readouterr().out
    assert "CREATE TABLE alembic_version" in sql
    for name in metadata().tables:
        assert f"CREATE TABLE {name} " in sql
    assert "postgresql://" not in sql
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_file_storage_cannot_escape_project(sessions, config_snapshot, tmp_path):
    config = config_snapshot.config
    config.storage.media_dir = "../elsewhere"
    with pytest.raises(ConfigError, match="media_dir"):
        ResearchServices(sessions, ConfigSnapshot(1, config), project_root=tmp_path)


@pytest.mark.asyncio
async def test_new_run_enqueues_and_worker_records_receipt(sessions, config_snapshot, tmp_path):
    services = ResearchServices(sessions, config_snapshot, project_root=tmp_path)
    async with services.transaction() as work:
        case = await work.cases.create("比较吸尘器")
        run = await work.runs.create(case.id, inputs={}, config=config_snapshot)
        task_id = await services.tasks.enqueue_in(work.session, TaskSpec(run.id, "demo", "sample"))

    async def handle(ctx):
        assert ctx.lease.task_id == task_id
        return "sample-receipt"

    worker = services.worker("local", {"demo": handle})
    assert await worker.run_once()
    assert not await worker.run_once()
    task = await services.tasks.get(task_id)
    assert task.status == TaskStatus.SUCCEEDED
    assert task.result_ref == "sample-receipt"


@pytest.mark.asyncio
async def test_constraint_error_rolls_back_domain_and_task_together(
    sessions, config_snapshot, tmp_path
):
    services = ResearchServices(sessions, config_snapshot, project_root=tmp_path)
    with pytest.raises(RepositoryError) as exc:
        async with services.transaction() as work:
            case = await work.cases.create("应一起回滚")
            run = await work.runs.create(case.id, inputs={}, config=config_snapshot)
            await services.tasks.enqueue_in(work.session, TaskSpec(run.id, "demo", "sample"))
            raise IntegrityError("PRIVATE", {}, ValueError("PRIVATE"))
    assert "PRIVATE" not in str(exc.value)
    async with sessions() as session:
        assert await session.scalar(select(ShoppingCase.id)) is None
    assert await services.tasks.claim("observer") is None


@pytest.mark.asyncio
async def test_worker_cleans_on_start_and_stops_without_waiting_for_interval(
    sessions, config_snapshot, tmp_path, monkeypatch, caplog
):
    services = ResearchServices(sessions, config_snapshot, project_root=tmp_path)
    stop = asyncio.Event()
    # 不暴露底层异常中的绝对路径，文件清理失败也要继续清理缓存。
    files = AsyncMock(side_effect=StorageError("PRIVATE_PATH"))
    cache = AsyncMock(side_effect=stop.set)
    monkeypatch.setattr(services.files, "cleanup_expired", files)
    monkeypatch.setattr(services.cache, "cleanup_expired", cache)
    await asyncio.wait_for(services.run_worker("local", {"demo": AsyncMock()}, stop), timeout=3)
    files.assert_awaited_once()
    cache.assert_awaited_once()
    assert "过期文件清理失败" in caplog.text and "PRIVATE_PATH" not in caplog.text
