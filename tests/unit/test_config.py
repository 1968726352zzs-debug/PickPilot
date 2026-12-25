"""只在临时项目上测试配置生命周期，禁止将单测修改写回用户正在编辑的配置。"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest

from pickpilot.core.config import ConfigManager
from pickpilot.core.config.loader import parse_document, yaml_codec
from pickpilot.core.config.schema import PromptCacheConfig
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


def test_model_route_edits_are_versioned(manager: ConfigManager) -> None:
    # 同时修改任务默认档位和执行上限，确认回滚后旧路由能原样复现。
    original = manager.reload()
    level = original.config.model.routing.tasks.review_analysis
    chosen = "low" if level != "low" else "high"
    saved = manager.save(
        {
            "model.routing.tasks.review_analysis": chosen,
            "model.routing.low.max_tokens": 2001,
        },
        expected_version=original.version,
    )
    assert saved.config.model.routing.tasks.review_analysis == chosen
    assert manager.check().model.routing.low.max_tokens == 2001
    with pytest.raises(ConfigError):
        manager.preview(
            {"model.routing.tasks.review_analysis": "invalid"}, expected_version=saved.version
        )
    restored = manager.rollback(original.version, expected_version=saved.version)
    assert restored.config.model.routing == original.config.model.routing


def _write_fixture_snapshot(root: Path, data: dict[str, object]) -> Path:
    # 只改临时项目的第一版快照，同时更新索引摘要，以便真正走进回滚兼容和字段校验。
    snapshot = root / ".pickpilot/history/pickpilot-config-v00000001.json"
    index = root / ".pickpilot/versions/00000001.json"
    raw = json.dumps(data).encode()
    entry = json.loads(index.read_bytes())
    entry["snapshot_digest"] = sha256(raw).hexdigest()
    snapshot.write_bytes(raw)
    index.write_text(json.dumps(entry), encoding="utf-8")
    return snapshot


@pytest.mark.parametrize(
    ("old_versions", "expected"),
    [
        ({}, {}),
        ({"common": "v1", "general": "v1"}, {"common": "v1", "general": "v1", "context": "v2"}),
        ({"general": "v1", "context": "v3"}, {"general": "v1", "context": "v3"}),
    ],
)
def test_rollback_legacy_context_uses_current_policy_only_for_missing_values(
    manager: ConfigManager,
    tmp_path: Path,
    old_versions: dict[str, str],
    expected: dict[str, str],
) -> None:
    first = manager.reload()
    old = first.config.model_dump(mode="json")
    del old["model"]["context"]
    old["agent"]["prompt_versions"] = old_versions
    current = manager.save(
        {
            "runtime.port": 8765,
            "model.context.max_calls": 8,
            "agent.prompt_versions": {**first.config.agent.prompt_versions, "context": "v2"},
        },
        expected_version=first.version,
    )
    snapshot = _write_fixture_snapshot(tmp_path, old)
    before = snapshot.read_bytes()

    # 用新进程模拟命令行回滚，不能依赖内存中已有 current 快照。
    restored = ConfigManager(tmp_path).rollback(first.version, expected_version=current.version)
    assert restored.config.runtime.port is None
    # 历史币种和版本不能借用当前价格，也不能继承当前的显式缓存策略。
    expected_context = current.config.model.context.model_copy(
        update={"prices": {}, "prompt_cache": PromptCacheConfig(mode="implicit")}
    )
    assert restored.config.model.context == expected_context
    assert restored.config.agent.prompt_versions == expected
    assert manager.check() == restored.config
    assert snapshot.read_bytes() == before


@pytest.mark.parametrize("context", [None, {}, {"max_calls": 1}])
def test_rollback_rejects_invalid_context_instead_of_filling_partial_policy(
    manager: ConfigManager, tmp_path: Path, context: object
) -> None:
    first = manager.reload()
    old = first.config.model_dump(mode="json")
    old["model"]["context"] = context
    _write_fixture_snapshot(tmp_path, old)
    before = manager.path.read_bytes()
    with pytest.raises(ConfigError, match=r"model\.context"):
        manager.rollback(first.version, expected_version=first.version)
    assert manager.current is first
    assert manager.path.read_bytes() == before
    assert len(manager.history()) == 1


def test_context_save_and_rollback_restore_versioned_values(manager: ConfigManager) -> None:
    first = manager.reload()
    for field in ("reserve_tokens", "image_tokens", "max_calls"):
        with pytest.raises(ConfigError, match=field):
            manager.preview({f"model.context.{field}": True}, expected_version=first.version)
    changed = manager.save(
        {
            "model.context.reserve_tokens": 100,
            "model.context.image_tokens": 500,
            "model.context.max_calls": 10,
            "agent.prompt_versions": {**first.config.agent.prompt_versions, "context": "v2"},
        },
        expected_version=first.version,
    )
    saved = manager.check()
    assert saved.model.context.reserve_tokens == 100
    assert saved.model.context.image_tokens == 500
    assert saved.model.context.max_calls == 10
    assert saved.agent.prompt_versions["context"] == "v2"
    restored = manager.rollback(first.version, expected_version=changed.version)
    assert restored.config == manager.check() == first.config


# 合成价表中以小数点区分模型版本，配置服务仍应把整张表当成一个可编辑字段。
_PRICE_PATH = "model.context.prices"
_TIER = {"up_to": 200, "input_per_million": 1, "output_per_million": 2}


def test_legacy_context_yaml_gets_defaults_on_save_only(manager: ConfigManager) -> None:
    yaml = yaml_codec()
    tree = yaml.load(manager.path)
    new_keys = ("target_ratio", "pressure_ratio", "recent_tokens", "prompt_cache", "prices")
    for key in new_keys:
        tree["model"]["context"].pop(key, None)
    with manager.path.open("w", encoding="utf-8") as handle:
        yaml.dump(tree, handle)
    before = manager.path.read_bytes()
    first = manager.reload()
    policy = first.config.model.context
    assert (policy.target_ratio, policy.pressure_ratio) == (0.6, 0.8)
    assert policy.recent_tokens is None and policy.prices == {}
    assert policy.prompt_cache.mode == "implicit"
    assert manager.path.read_bytes() == before

    prices = {"model.1": [_TIER]}
    changes = {"model.context.recent_tokens": 0, _PRICE_PATH: prices}
    assert manager.preview(changes, expected_version=first.version) == tuple(changes)
    assert manager.path.read_bytes() == before
    saved = manager.save(changes, expected_version=first.version)
    assert saved.config.model.context.recent_tokens == 0
    assert saved.config.model.context.prompt_cache.mode == "implicit"
    assert saved.config.model.context.prices["model.1"][0].model_dump(exclude_none=True) == _TIER
    assert set(new_keys) <= yaml.load(manager.path)["model"]["context"].keys()
    assert manager.reload().config == saved.config
    cleared = manager.rollback(first.version, expected_version=saved.version)
    assert manager.check() == cleared.config == first.config
    restored = manager.rollback(saved.version, expected_version=cleared.version)
    assert manager.check() == restored.config == saved.config


def test_price_table_preserves_user_notes_and_requires_units(manager: ConfigManager) -> None:
    first = manager.reload()
    manager.save({_PRICE_PATH: {"model.1": [_TIER]}}, expected_version=first.version)
    lines = manager.path.read_text(encoding="utf-8").splitlines()
    index = next(i for i, line in enumerate(lines) if line.strip().startswith("- up_to: 200"))
    note = "# 我的第二档说明"
    lines[index] = lines[index].split("#", 1)[0] + note
    manager.path.write_text("\n".join(lines), encoding="utf-8")
    edited = manager.reload()

    # 前面插入新档位后，原说明继续跟随上限 200，不能错绑到列表第一项。
    tiers = [{**_TIER, "up_to": 100}, {**_TIER, "output_per_million": 2.5}]
    saved = manager.save(
        {_PRICE_PATH: {"model.1": tiers, "model-2": [_TIER]}}, expected_version=edited.version
    )
    assert manager.check() == saved.config
    lines = manager.path.read_text(encoding="utf-8").splitlines()
    assert "up_to: 200" in next(line for line in lines if note in line)
    index = next(i for i, line in enumerate(lines) if line.strip().startswith("input_per_million:"))
    lines[index] = lines[index].split("#", 1)[0] + "# English only"
    manager.path.write_text("\n".join(lines), encoding="utf-8")
    with pytest.raises(ConfigError, match="prices.*input_per_million.*中文注释"):
        manager.reload()
    assert manager.current is saved


@pytest.mark.parametrize("has_context", [False, True])
def test_legacy_context_rollback_never_relabels_current_rates(
    manager: ConfigManager, tmp_path: Path, has_context: bool
) -> None:
    first = manager.reload()
    old = first.config.model_dump(mode="json")
    if has_context:
        old["model"]["context"] = {"reserve_tokens": 12, "image_tokens": 20, "max_calls": 3}
    else:
        del old["model"]["context"]
    old["budget"].update(currency="USD", pricing_version="fixture-old")
    snapshot = _write_fixture_snapshot(tmp_path, old)
    before = snapshot.read_bytes()
    current = manager.save(
        {
            "model.context.max_calls": 9,
            "model.context.target_ratio": 0.5,
            "model.context.pressure_ratio": 0.7,
            "model.context.recent_tokens": 24,
            "model.context.prompt_cache.mode": "explicit",
            "model.context.prompt_cache.ttl": "1h",
            _PRICE_PATH: {"model.1": [_TIER]},
            "budget.currency": "CNY",
            "budget.pricing_version": "fixture-current",
        },
        expected_version=first.version,
    )
    restored = ConfigManager(tmp_path).rollback(first.version, expected_version=current.version)
    context = restored.config.model.context
    assert context.max_calls == (3 if has_context else 9)
    assert (context.target_ratio, context.pressure_ratio, context.recent_tokens) == (0.5, 0.7, 24)
    assert restored.config.budget.pricing_version == "fixture-old"
    assert restored.config.budget.currency == "USD"
    assert context.prices == {}
    assert context.prompt_cache == PromptCacheConfig(mode="implicit")
    assert manager.check() == restored.config
    assert snapshot.read_bytes() == before


def test_cache_policy_and_tier_notes_survive_edit_and_rollback(manager: ConfigManager) -> None:
    # 模拟用户只添加了空分组。首次保存需要把它展开，补齐所有子字段和中文说明。
    yaml = yaml_codec()
    tree = yaml.load(manager.path)
    tree["model"]["context"].update(prompt_cache={}, prices={})
    with manager.path.open("w", encoding="utf-8") as handle:
        yaml.dump(tree, handle)
    first = manager.reload()
    policy = first.config.model.context.prompt_cache
    assert policy == PromptCacheConfig()
    tier = {
        **_TIER,
        "implicit_read_per_million": 0.3,
        "cache_read_per_million": 0.2,
        "cache_write_5m_per_million": 1.2,
        "cache_write_1h_per_million": 2.4,
    }
    changes = {
        "model.context.prompt_cache.mode": "explicit",
        "model.context.prompt_cache.ttl": "1h",
        "model.context.prompt_cache.min_prefix_tokens": 2048,
        "model.context.prompt_cache.min_reuses": 3,
        "model.context.prompt_cache.wait_seconds": 0,
        "model.context.prompt_cache.max_entries": 16,
        _PRICE_PATH: {"model.1": [tier]},
    }
    assert manager.preview(changes, expected_version=first.version) == tuple(changes)
    saved = manager.save(changes, expected_version=first.version)
    context = manager.reload().config.model.context
    assert context == saved.config.model.context
    assert context.prices["model.1"][0].model_dump() == tier
    assert context.prompt_cache == PromptCacheConfig(
        mode="explicit",
        ttl="1h",
        min_prefix_tokens=2048,
        min_reuses=3,
        wait_seconds=0,
        max_entries=16,
    )

    lines = manager.path.read_text(encoding="utf-8").splitlines()
    key = "cache_write_1h_per_million:"
    index = next(i for i, line in enumerate(lines) if line.strip().startswith(key))
    note = "# 本地核过的一小时单价"
    lines[index] = lines[index].partition("#")[0] + note
    manager.path.write_text("\n".join(lines), encoding="utf-8")
    edited = manager.reload()
    # 只给普通输入、输出价时须清空四个可选费率。恢复价格时仍保留当前文件的手工备注。
    changed = manager.save(
        {"model.context.prompt_cache.mode": "implicit", _PRICE_PATH: {"model.1": [_TIER]}},
        expected_version=edited.version,
    )
    assert changed.config.model.context.prices["model.1"][0].model_dump(exclude_none=True) == _TIER
    restored = manager.rollback(saved.version, expected_version=changed.version)
    assert manager.check() == restored.config == saved.config
    assert note in manager.path.read_text(encoding="utf-8")

    # 对缺少中文注释的嵌套费率给出字段路径，不能发布这次手工改动。
    text = manager.path.read_text(encoding="utf-8").replace(note, "# English only")
    manager.path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="prices.*cache_write_1h_per_million.*中文注释"):
        manager.reload()
    assert manager.current is restored


def test_pre_cache_snapshot_keeps_base_rates_only(manager: ConfigManager, tmp_path: Path) -> None:
    first = manager.reload()
    old = first.config.model_dump(mode="json")
    del old["model"]["context"]["prompt_cache"]
    old["model"]["context"]["prices"] = {"model.1": [_TIER]}
    snapshot = _write_fixture_snapshot(tmp_path, old)
    before = snapshot.read_bytes()
    current = manager.save(
        {
            "model.context.prompt_cache.mode": "explicit",
            _PRICE_PATH: {"model.1": [{**_TIER, "cache_write_5m_per_million": 1.5}]},
        },
        expected_version=first.version,
    )
    # 同名模型、相同档位的旧价表仍应准确恢复，不能保留当时未配置的写入费率。
    restored = ConfigManager(tmp_path).rollback(first.version, expected_version=current.version)
    policy = restored.config.model.context
    assert policy.prompt_cache.mode == "implicit"
    assert policy.prices["model.1"][0].model_dump(exclude_none=True) == _TIER
    assert manager.check() == restored.config
    assert snapshot.read_bytes() == before
