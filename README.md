# PickPilot

PickPilot 用于对比商品、整理证据并给出购买建议。当前已实现 [M01 工程与配置管理](docs/PickPilot-V1.0-Technical-Architecture.md#m01-工程与配置管理)。这一阶段可以在本地检查、加载、保存和回滚配置。商品调研和设置页面按后续模块开发。

## 本地运行

在项目根目录执行以下命令。开发环境使用 Python 3.12 和 uv，依赖版本记录在 [uv.lock](uv.lock)。

```powershell
uv sync --locked
uv run pickpilot
```

默认只检查 [config/config.yaml](config/config.yaml)，显示实际文件位置、分组数和未定值数量。配置检查和版本管理都不会调用外部商品服务、读取系统密钥或产生调研费用。也可以通过 `uv run python -m pickpilot` 进入同一命令行。

| 想做什么 | 命令 |
| --- | --- |
| 列出尚未定值的参数路径 | `uv run pickpilot config check --pending` |
| 首次建立版本，或手工编辑后确认新版本 | `uv run pickpilot config reload` |
| 查看版本号、UTC 时间、变更类型和回滚来源 | `uv run pickpilot config history` |
| 当前为版本 2，恢复版本 1 的参数 | `uv run pickpilot config rollback 1 --expect 2` |

回滚示例中的两个数字要替换为实际版本。先执行一次 `reload`，再编辑文件，才有修改前的版本可恢复。重复加载同一份文件沿用原版本。回滚产生参数变化时会追加一条新记录。若版本已经过期或文件中存在尚未加载的修改，先核对文件再重新加载。

每次命令都是独立进程。长期运行的服务需在自己的进程里调用 `ConfigManager.reload()`，才能切换它正在使用的版本。

## 修改配置

所有可调业务参数统一写在 [config/config.yaml](config/config.yaml)，无需设置环境变量。固定字段名和中文注释要保留。每个独立的补查条件也要注明用途。

- `null` 表示尚未决定。比如 `runtime.max_retries` 设为 `0` 是明确不重试，设为 `null` 则需要在启用相应功能前确定。
- 类型和关联条件一起检查。比如将 `rag.chunk_size` 和 `rag.chunk_overlap` 都填为 128，校验会指出重叠长度必须小于片段长度。
- 首次加载失败时需要修复文件。已运行的进程保留最后一次有效配置，留给用户修正磁盘上的错误。程序不会悄悄用历史记录替代当前文件。
- `storage.history_dir` 指定项目内的快照目录，初始值是 `.pickpilot/history`。索引固定在 `.pickpilot/versions`。变更目录后保留旧目录，以便回滚旧版。两个目录都属于本机运行数据。
- 回滚恢复的是参数。写入时保留当前文件的中文说明和分组顺序，私有备注不会存进历史。恢复当前已移除的额外补查条件时，程序会补上通用中文说明。
- `credential_refs` 仅填写当前 Windows 用户的通用凭据目标名称。密钥、口令、连接串只放在系统凭据管理器中。常见密钥格式会被拦截，普通文本形式的口令与别名可能无法自动区分。请勿把敏感信息写入任何字段或注释。

## 从一次加载读懂代码

建议先弄清楚每一步接收什么、返回什么，再阅读具体实现。

| 顺序 | 文件 | 重点 |
| --- | --- | --- |
| 1 | [main.py](src/pickpilot/main.py) | 看命令如何分发到只读检查或有版本记录的加载 |
| 2 | [manager.py](src/pickpilot/core/config/manager.py) | 跟进 `reload()`，看何时才把新配置交给业务模块 |
| 3 | [loader.py](src/pickpilot/core/config/loader.py) 和 [schema.py](src/pickpilot/core/config/schema.py) | 一个负责读 YAML、识别注释和定位错误，另一个用 Pydantic 定义类型及业务约束 |
| 4 | [writer.py](src/pickpilot/core/config/writer.py) 和 [history.py](src/pickpilot/core/config/history.py) | 从 `save()` 和 `rollback()` 看版本检查、保留注释、原子替换和失败清理 |
| 5 | [凭据管理器](src/pickpilot/core/credentials/manager.py) | 看如何仅按别名读取单条凭据、释放系统缓冲区，以及用模拟后端隔离测试 |

例如，应用启动时创建一个管理器。每轮调研拿一份版本快照，后续重新加载不会改变已开始的任务。

```python
from pickpilot.core.config import ConfigManager

manager = ConfigManager()
snapshot = manager.reload()  # 首次执行会创建本地版本
config = snapshot.config
print(snapshot.version, config.sources.primary.provider)

# 在真正启用相应模块之前，检查它依赖的参数。缺失时一次列出所有字段路径。
# snapshot.require("model.text", "model.timeout_seconds")
```

设置页可先调用 `manager.preview(changes, expected_version=snapshot.version)` 获取变更路径，再用 `manager.save(changes, expected_version=snapshot.version)` 提交同一批修改。这里的 `changes` 是以完整字段路径为键的字典，例如 `{"runtime.max_retries": 0}`。两个窗口同时保存时，旧版本会收到冲突提示。

后续调研档案调用 `snapshot.redacted()` 获取隐藏了凭据别名、监听地址和本地目录的内容。实际付费动作还需在执行时检查最新限额和用户授权，历史配置版本本身不授予任何权限。

## 离线开发检查

```powershell
uv run --locked pytest -q
uv run --locked ruff check src tests
uv run --locked ruff format --check src tests
uv run --locked mypy src
```

[配置生命周期测试](tests/unit/test_config.py) 使用临时项目副本模拟冲突、文件写入失败和版本回退。[凭据测试](tests/unit/test_credentials.py) 使用模拟后端和内存中的 Windows 结构体。其他测试覆盖 [配置规则](tests/unit/test_schema.py) 和 [命令行](tests/unit/test_cli.py)。
