# PickPilot

PickPilot 用于对比商品、整理证据并给出购买建议。当前已实现 [M01 工程与配置管理](docs/PickPilot-V1.0-Technical-Architecture.md#m01-工程与配置管理) 和 [M02 数据存储与后台任务](#m02-本机数据库)。商品调研处理器和设置页面在后续模块接入。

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

## M02 本机数据库

本机使用 PostgreSQL 18.7，数据在 `D:\PostgreSQL\18\data`，仅监听 `127.0.0.1:5432`。应用以普通角色 `pickpilot` 连接 `PickPilot`，库名保留大小写。当前 Windows 用户的凭据管理器保存连接串，[配置文件](config/config.yaml) 中的 `credential_refs.database` 只保存别名。

**日常检查**　在项目根目录执行 `uv run --locked pickpilot db check`。成功时会打印库名、角色、服务端版本和迁移版本。当前迁移与目标相同就不需要升级。

**重启电脑后**　这个实例由当前用户启动，没有注册为 Windows 服务。先查状态，只有未运行时才启动。结束开发后可按需停止。使用 [pg_ctl](https://www.postgresql.org/docs/current/app-pg-ctl.html) 管理此实例。

```powershell
$pgCtl = 'D:\PostgreSQL\18\pgsql\bin\pg_ctl.exe'
$data = 'D:\PostgreSQL\18\data'
& $pgCtl status -D $data
if ($LASTEXITCODE -eq 3) {
    & $pgCtl start -D $data -l "$data\server.log" -w
}
uv run --locked pickpilot db check
```

停止前先结束正在执行的任务，再在同一窗口执行 `& $pgCtl stop -D $data -m fast -w`。这个命令会断开该实例的连接并回滚尚未提交的事务。

### 新环境初始化顺序

本机已完成建库和迁移，不要重复执行建库脚本。

1. 准备空的 PostgreSQL 实例。在维护库 `postgres` 中由管理员通过 psql 执行一次 [create_pickpilot.sql](scripts/postgres/create_pickpilot.sql)，创建登录角色和应用库。仅此步骤由启动方给 psql 子进程临时传入随机口令 `PICKPILOT_SETUP_PASSWORD`。脚本发现同名库或角色会停止。
2. 在当前用户的 Windows 通用凭据中保存应用的完整 PostgreSQL 连接串。目标名称与 `credential_refs.database` 一致，口令字段存放连接串，格式为 `postgresql://用户:经URL编码的口令@主机:端口/库名`。管理凭据分开存放，应用只读取自己的凭据。
3. 使用 `uv run --locked pickpilot db check` 核对目标。首次初始化或有新迁移时用 `uv run --locked pickpilot db upgrade`，Alembic 会按顺序执行尚未应用的迁移，包括 [首版迁移](migrations/versions/0001_m02.py)。不要直接运行迁移文件。降级会删除表和数据，仅在独立临时库中检验。
4. `uv run --locked pickpilot db sql` 可以离线预览从空库开始的完整升级 SQL。预览不会连接数据库。在同一库中通过 Alembic 升级后，无需再执行导出的 SQL。

### 从一次任务读懂 M02

[服务入口](src/pickpilot/core/services.py) 用同一个配置快照装配连接池、队列、缓存和文件存储。下面的示例会写入当前连接的库。只想学习流程时，可运行 `uv run --locked pytest tests/unit/test_database.py -q`，它只写临时目录。

```python
from pickpilot.core.config import ConfigManager
from pickpilot.core.services import open_services
from pickpilot.core.tasks import TaskSpec

async def handle_demo(ctx):
    return f"demo/{ctx.lease.task_id}"  # 实际处理器会返回结果引用

async def example():
    snapshot = ConfigManager().reload()
    async with open_services(snapshot) as services:
        async with services.transaction() as work:
            case = await work.cases.create("比较吸尘器")
            run = await work.runs.create(case.id, inputs={"地面": "木地板"}, config=snapshot)
            spec = TaskSpec(run.id, "demo", "wood-floor")
            job = await services.tasks.enqueue_in(work.session, spec)

        worker = services.worker("local", {"demo": handle_demo})
        await worker.run_once()
        print((await services.tasks.get(job)).status)
```

- [事务](src/pickpilot/core/database/transaction.py) 把选购、调研版本和任务一起提交。任何一步失败都会回滚。耗时查询在事务提交后交给 [Worker](src/pickpilot/core/tasks/worker.py)。`run_once()` 最多领取一项已注册类型的任务，结果按任务编号查询。
- [队列](src/pickpilot/core/tasks/queue.py) 按任务依赖、优先级和并发限制分配租约。付费处理器应在发送前调用 `await ctx.mark_dispatched(request_id)`。如果已发送但结果不明，任务进入待核账，核对供应商回执后调用 `reconcile()`。普通请求也只有显式声明可安全重试时才自动重试。
- [缓存](src/pickpilot/core/cache/service.py) 按选购、授权范围和查询内容复用结果，报价有单独的有效期。[文件存储](src/pickpilot/core/storage/service.py) 在授权过期后拒绝读取。业务层负责核验授权并分配授权标识，撤回授权时调用 `files.revoke()`。一个数据库使用一个专用媒体目录。
- 常驻处理任务时调用 `await services.run_worker(worker_id, handlers, stop)`，`stop` 是 `asyncio.Event`。启动时和每隔 `storage.cleanup_interval_seconds` 秒检查过期文件与缓存。退出期间暂停物理清理，重启后补扫。单次执行 `run_once()` 和命令行检查都不会启动常驻进程。

## 离线开发检查

```powershell
uv run --locked pytest -q
uv run --locked ruff check src tests migrations
uv run --locked ruff format --check src tests migrations
uv run --locked mypy src
```

[配置生命周期测试](tests/unit/test_config.py) 使用临时项目副本模拟冲突、文件写入失败和版本回退。[凭据测试](tests/unit/test_credentials.py) 使用模拟后端和内存中的 Windows 结构体。其他测试覆盖 [配置规则](tests/unit/test_schema.py) 和 [命令行](tests/unit/test_cli.py)。

M02 离线用例在临时 SQLite 库中验证事务、版本、队列、缓存和文件权限。默认 `pytest` 只运行 `tests/unit`。

[PostgreSQL 联调](tests/integration/test_postgres.py) 需要单独授权和本机管理员凭据别名。显式运行 `uv run --locked pytest tests/integration -q -s --pg-admin-ref 'PickPilot/PostgreSQL/127.0.0.1:5432/postgres'` 会在本机实例创建随机命名的临时库，以普通应用角色验证迁移、并发领取、失败回滚、连接池重建和待核账恢复，最后只删除本次创建的临时库。
