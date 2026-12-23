"""只在临时项目上测试配置生命周期，禁止将单测修改写回用户正在编辑的配置。"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from pickpilot.core.config import ConfigManager
from pickpilot.core.config.loader import parse_document, yaml_codec
from pickpilot.core.exceptions import ConfigConflictError, ConfigError

PROJECT = Path(__file__).resolve().parents[2]


@pytest.fixture
def manager(tmp_path: Path) -> ConfigManager:
    # 先把依赖的值设为确定的测试输入，避免用户以后改了端口、预算等，测试跟着失效。
    service = ConfigManager(tmp_path)
    service.path.parent.mkdir()
    yaml = yaml_codec()
    tree = yaml.load(PROJECT / "config/config.yaml")
    tree["runtime"].update(port=None, max_retries=0)
    tree["memory"]["enabled"] = False
    tree["model"].update(text=None, timeout_seconds=None)
    tree["storage"]["history_dir"] = ".pickpilot/history"
    tree["credential_refs"]["everyinfra"] = "UnitTest/Local/Example"
    tree["rag"].update(chunk_size=None, chunk_overlap=None)
    yaml.dump(tree, service.path)
    return service


def test_project_source_is_independent_of_launch_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PICKPILOT_CONFIG", str(tmp_path / "other.yaml"))
    service = ConfigManager()
    assert service.path == PROJECT / "config/config.yaml"
    assert service.check().sources.analysis.requireEvidenceReferences is True


def test_startup_does_not_fall_back_to_a_snapshot(manager: ConfigManager, tmp_path: Path) -> None:
    manager.reload()
    manager.path.unlink()
    fresh = ConfigManager(tmp_path)
    with pytest.raises(ConfigError, match="找不到项目配置"):
        fresh.reload()
    with pytest.raises(ConfigError, match="尚无有效配置"):
        _ = fresh.current
    assert len(fresh.history()) == 1


def test_invalid_reload_keeps_last_valid_config_and_file(manager: ConfigManager) -> None:
    first = manager.reload()
    invalid = manager.path.read_bytes().replace(b"port: null", b'port: "PRIVATE_INPUT"')
    manager.path.write_bytes(invalid)
    with pytest.raises(ConfigError, match="runtime.port") as exc:
        manager.reload()
    assert "PRIVATE_INPUT" not in str(exc.value)
    assert manager.current is first
    assert manager.path.read_bytes() == invalid
    assert len(manager.history()) == 1


@pytest.mark.parametrize(
    ("raw", "hint"),
    [
        (b"\xff", "UTF-8"),
        (b"runtime: null\nruntime: PRIVATE_INPUT", "第 2 行.*重复键"),
        (b"runtime: [PRIVATE_INPUT", "YAML"),
        (b"runtime: &private PRIVATE_INPUT", "锚点"),
        (b"runtime: !local PRIVATE_INPUT", "标签"),
        (b"[]", "根节点"),
        (b"", "根节点"),
    ],
)
def test_malformed_yaml_is_safe_to_diagnose(raw: bytes, hint: str) -> None:
    with pytest.raises(ConfigError, match=hint) as exc:
        parse_document(raw)
    assert "PRIVATE_INPUT" not in str(exc.value)


@pytest.mark.parametrize(
    ("needle", "path"),
    [
        ("runtime:", "runtime"),
        ("  port:", "runtime.port"),
        ("      - access_allowed", "sources.supplement.requireAll"),
    ],
)
def test_chinese_notes_are_checked(manager: ConfigManager, needle: str, path: str) -> None:
    lines = manager.path.read_text(encoding="utf-8").splitlines()
    line = next(i for i, text in enumerate(lines) if text.startswith(needle))
    lines[line] = lines[line].split("#", 1)[0] + "# English only"
    manager.path.write_text("\n".join(lines), encoding="utf-8")
    with pytest.raises(ConfigError, match=path + ".*中文注释"):
        manager.check()


def test_module_readiness_and_redacted_snapshot(manager: ConfigManager) -> None:
    active = manager.reload()
    active.require("runtime.max_retries", "memory.enabled")
    with pytest.raises(ConfigError, match="model.text.*model.timeout_seconds"):
        active.require("model.text", "model.timeout_seconds")
    with pytest.raises(ConfigError, match="未知"):
        active.require("model.typo")
    report = json.dumps(active.redacted())
    assert "UnitTest/Local/Example" not in report
    assert "history_dir" not in report
    assert "credential_refs" not in report
    assert "UnitTest/Local/Example" not in repr(active)


def test_save_preview_and_run_isolation(manager: ConfigManager, tmp_path: Path) -> None:
    first = manager.reload()
    first.config.sources.primary.commerce.platforms.clear()
    assert manager.current.config.sources.primary.commerce.platforms
    changes = {"rag.chunk_size": 128, "rag.chunk_overlap": 16, "runtime.max_retries": 0}
    before = manager.path.read_bytes()
    assert manager.preview(changes, expected_version=1) == ("rag.chunk_size", "rag.chunk_overlap")
    assert manager.path.read_bytes() == before
    assert len(manager.history()) == 1

    second = manager.save(changes, expected_version=1)
    assert second.version == 2
    assert first.config.rag.chunk_size is None
    assert second.config.rag.chunk_size == 128
    assert manager.save(changes, expected_version=2).version == 2
    assert ConfigManager(tmp_path).reload().version == 2
    assert [entry.action for entry in manager.history()] == ["load", "save"]


def test_save_and_rollback_preserve_comments_order_and_encoding(manager: ConfigManager) -> None:
    # Windows 用户可能使用带 BOM 和 CRLF 的文件。手工补充的注释也属于用户内容。
    note = "# 我的学习笔记，仅保留在源文件"
    text = note + "\n" + manager.path.read_text(encoding="utf-8")
    manager.path.write_bytes(text.replace("\n", "\r\n").encode("utf-8-sig"))
    old = manager.reload()
    expected_notes = [line.split("#", 1)[1] for line in text.splitlines() if "#" in line]
    old_tree = yaml_codec().load(text)
    updates = {
        "runtime.port": 8765,
        "model.text": "true",
        "model.role_overrides": {"分析员": "测试模型"},
        "model.fallback_order": ["测试模型一", "测试模型二"],
    }
    second = manager.save(updates, expected_version=old.version)
    assert second.config.model.text == "true"
    assert manager.check().model.role_overrides == {"分析员": "测试模型"}
    for step in ("保存", "回滚"):
        if step == "回滚":
            restored = manager.rollback(old.version, expected_version=second.version)
            assert restored.version == 3
            assert restored.config == old.config
        data = manager.path.read_bytes()
        assert data.startswith(b"\xef\xbb\xbf")
        assert b"\n" not in data.replace(b"\r\n", b"")
        result = data.decode("utf-8-sig")
        assert [
            line.split("#", 1)[1] for line in result.splitlines() if "#" in line
        ] == expected_notes
        assert list(yaml_codec().load(result)) == list(old_tree)
    assert manager.history()[-1].restored_from == 1
    for path in manager.path.parents[1].rglob("*.json"):
        assert note not in path.read_text(encoding="utf-8")


def test_invalid_batch_changes_nothing(manager: ConfigManager) -> None:
    first = manager.reload()
    before = manager.path.read_bytes()
    with pytest.raises(ConfigError, match="rag.chunk_overlap"):
        manager.save(
            {"runtime.port": 5001, "rag.chunk_size": 80, "rag.chunk_overlap": 80},
            expected_version=1,
        )
    with pytest.raises(ConfigError, match="完整字段路径"):
        manager.save({"runtime.porrt": 6000}, expected_version=1)
    assert manager.current is first
    assert manager.path.read_bytes() == before
    assert len(manager.history()) == 1


def test_external_comment_edit_requires_explicit_reload(manager: ConfigManager) -> None:
    manager.reload()
    data = manager.path.read_bytes() + "\n# 手工说明\n".encode()
    manager.path.write_bytes(data)
    with pytest.raises(ConfigConflictError):
        manager.save({"runtime.port": 8765}, expected_version=1)
    assert data == manager.path.read_bytes()
    assert manager.reload().version == 2


def test_simultaneous_writers_do_not_overwrite_each_other(
    manager: ConfigManager, tmp_path: Path
) -> None:
    # 两个独立实例都从版本 1 发起写入。用屏障让它们真正争用一把锁。
    manager.reload()
    barrier = Barrier(2)

    def save(port: int) -> int | None:
        other = ConfigManager(tmp_path)
        barrier.wait(timeout=10)
        try:
            return other.save({"runtime.port": port}, expected_version=1).config.runtime.port
        except ConfigConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, [8765, 9876]))
    assert results.count(None) == 1
    assert manager.reload().config.runtime.port == next(port for port in results if port)
    assert len(manager.history()) == 2


def test_write_failure_does_not_publish_version(
    manager: ConfigManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first = manager.reload()
    before = manager.path.read_bytes()
    replace = os.replace

    def fail_on_config(source: Path, destination: Path) -> None:
        if destination == manager.path:
            raise PermissionError("PRIVATE_INPUT")
        replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_on_config)
        with pytest.raises(ConfigError, match="权限") as exc:
            manager.save({"runtime.port": 8765}, expected_version=1)
    assert "PRIVATE_INPUT" not in str(exc.value)
    assert manager.path.read_bytes() == before
    assert manager.current is first
    assert len(manager.history()) == 1
    assert not list(tmp_path.rglob("*.tmp"))
    assert manager.save({"runtime.port": 8765}, expected_version=1).version == 2


def test_history_path_change_and_tampered_snapshot(manager: ConfigManager, tmp_path: Path) -> None:
    manager.reload()
    for invalid in ("../outside", ".git", None):
        with pytest.raises(ConfigError, match="storage.history_dir"):
            manager.save({"storage.history_dir": invalid}, expected_version=1)
    manager.save({"storage.history_dir": "local/archives"}, expected_version=1)
    assert list((tmp_path / "local/archives").glob("*.json"))
    restored = ConfigManager(tmp_path).rollback(1, expected_version=2)
    assert restored.config.storage.history_dir == ".pickpilot/history"

    archive = next((tmp_path / "local/archives").glob("*.json"))
    archive.write_bytes(b"{}")
    before = manager.path.read_bytes()
    with pytest.raises(ConfigError, match="快照内容已变化"):
        manager.rollback(2, expected_version=3)
    assert manager.path.read_bytes() == before
    with pytest.raises(ConfigError, match="找不到配置版本"):
        manager.rollback(99, expected_version=3)


def test_debug_view_hides_private_notes_and_aliases(manager: ConfigManager) -> None:
    raw = b"# PRIVATE_NOTE\n" + manager.path.read_bytes()
    representation = repr(parse_document(raw))
    assert "PRIVATE_NOTE" not in representation
    assert "UnitTest/Local/Example" not in representation


def test_orphaned_snapshot_never_blocks_or_gets_overwritten(
    manager: ConfigManager, tmp_path: Path
) -> None:
    manager.reload()
    orphan = tmp_path / ".pickpilot/history/pickpilot-config-v00000002.json"
    orphan.write_bytes(b"unfinished")
    saved = manager.save({"runtime.port": 9876}, expected_version=1)
    assert saved.version == 3
    assert orphan.read_bytes() == b"unfinished"
    assert [entry.version for entry in manager.history()] == [1, 3]
    assert ConfigManager(tmp_path).reload().version == 3


def test_rollback_recovers_removed_custom_condition(manager: ConfigManager) -> None:
    # 恢复旧条件时，保留当前条件的说明，只给已经不在本文件里的那一项补说明。
    first = manager.reload()
    required = first.config.sources.supplement.requireAll
    key = "sources.supplement.requireAll"
    extra = [*required, "custom_check"]
    manager.save({key: extra}, expected_version=1)
    manager.save({key: required}, expected_version=2)
    restored = manager.rollback(2, expected_version=3)
    assert restored.config.sources.supplement.requireAll == extra
    assert "custom_check" in manager.path.read_text(encoding="utf-8")
    assert manager.check() == restored.config
