"""从命令行入口检查输出和写入结果，所有改动只作用于 pytest 分配的临时项目。"""

import runpy
import sys
from pathlib import Path
from shutil import copyfile

import pytest

from pickpilot.core.config import ConfigManager
from pickpilot.core.config.loader import yaml_codec
from pickpilot.main import main


@pytest.fixture
def manager(tmp_path: Path) -> ConfigManager:
    # 先复制再编辑，保留项目现有结构及中文注释。下面的别名只是输出检查用的标记。
    destination = tmp_path / "config/config.yaml"
    destination.parent.mkdir()
    copyfile(Path(__file__).resolve().parents[2] / "config/config.yaml", destination)
    yaml = yaml_codec()
    data = yaml.load(destination)
    data["storage"]["history_dir"] = ".pickpilot/history"
    data["credential_refs"]["database"] = "CLI_TEST_PRIVATE_ALIAS"
    data["runtime"].update(port=None, max_retries=0)
    data["memory"]["enabled"] = False
    data["model"]["fallback_order"] = []
    data["research"]["provider_concurrency"] = {}
    yaml.dump(data, destination)
    return ConfigManager(project_root=tmp_path)


def _edit_port(manager: ConfigManager, value: int | str) -> None:
    # 模拟用户在编辑器中手工修改配置，下一条命令才决定是否加载。
    yaml = yaml_codec()
    data = yaml.load(manager.path)
    data["runtime"]["port"] = value
    yaml.dump(data, manager.path)


def test_default_is_read_only_check(
    manager: ConfigManager, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = manager.path.read_bytes()
    files = set(tmp_path.rglob("*"))
    assert main([], manager=manager) == 0
    default = capsys.readouterr()
    assert main(["config", "check"], manager=manager) == 0
    assert capsys.readouterr() == default
    assert default.err == ""
    assert str(manager.path) in default.out
    assert "配置校验：通过" in default.out
    assert "配置分组：" in default.out and "尚未定值：" in default.out
    assert "runtime.port" not in default.out
    assert "CLI_TEST_PRIVATE_ALIAS" not in default.out
    assert manager.path.read_bytes() == before
    assert set(tmp_path.rglob("*")) == files
    assert manager.history() == []


def test_pending_lists_only_unset_paths(
    manager: ConfigManager, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "check", "--pending"], manager=manager) == 0
    output = capsys.readouterr().out
    paths = [line.strip() for line in output.splitlines() if line.startswith("  ")]
    assert f"尚未定值：{len(paths)}" in output.splitlines()
    assert "runtime.port" in paths
    assert "runtime.max_retries" not in paths
    assert "memory.enabled" not in paths
    assert "model.fallback_order" not in paths
    assert "research.provider_concurrency" not in paths
    assert "credential_refs.database" not in paths
    assert "CLI_TEST_PRIVATE_ALIAS" not in output


def test_reload_then_rollback_across_invocations(
    manager: ConfigManager, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 每条命令重新创建管理器，确保回滚只依赖已经记录的版本，不依赖上一条命令的内存。
    def invoke(*args: str) -> int:
        return main(["config", *args], manager=ConfigManager(project_root=tmp_path))

    assert invoke("history") == 0
    assert "暂无配置版本" in capsys.readouterr().out
    assert invoke("reload") == 0
    _edit_port(manager, 8081)
    assert invoke("reload") == 0
    assert manager.check().runtime.port == 8081
    assert "CLI_TEST_PRIVATE_ALIAS" not in capsys.readouterr().out

    # 看到版本 1 时发起的回滚必须失败，避免覆盖后来加载的端口。
    assert invoke("rollback", "1", "--expect", "1") == 1
    assert capsys.readouterr().err
    assert manager.check().runtime.port == 8081
    assert len(manager.history()) == 2

    assert invoke("rollback", "1", "--expect", "2") == 0
    assert manager.check().runtime.port is None
    assert "新版本号：3" in capsys.readouterr().out
    assert invoke("history") == 0
    history = capsys.readouterr().out
    rows = sorted(manager.history(), key=lambda entry: entry.version)
    assert f"1\t{rows[0].created_at}\t加载\t-" in history
    assert f"3\t{rows[2].created_at}\t回滚\t1" in history
    assert "CLI_TEST_PRIVATE_ALIAS" not in history


@pytest.mark.parametrize(
    "args",
    [["1"], ["0", "--expect", "2"], ["1", "--expect", "abc"], ["1", "--exp", "2"]],
)
def test_rollback_requires_explicit_positive_versions(
    manager: ConfigManager, args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["config", "rollback", *args], manager=manager) == 2
    assert capsys.readouterr().err
    assert manager.history() == []


def test_validation_failure_shows_field_without_value(
    manager: ConfigManager, capsys: pytest.CaptureFixture[str]
) -> None:
    _edit_port(manager, "INVALID_PRIVATE_VALUE")
    assert main(["config", "check"], manager=manager) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert "runtime.port" in result.err
    assert "INVALID_PRIVATE_VALUE" not in result.err
    assert "Traceback" not in result.err


def test_module_entrypoint_uses_same_read_only_default(
    manager: ConfigManager, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 用临时项目替换默认构造器，运行 python -m 的入口时也不会接触真实项目历史。
    monkeypatch.setattr("pickpilot.main.ConfigManager", lambda: manager)
    monkeypatch.setattr(sys, "argv", ["pickpilot"])
    with pytest.raises(SystemExit) as result:
        runpy.run_module("pickpilot", run_name="__main__")
    assert result.value.code == 0
    assert str(manager.path) in capsys.readouterr().out
    assert manager.history() == []
