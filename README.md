# PickPilot

PickPilot 用于对比商品、整理证据并给出购买建议。当前已实现 [M01 工程与配置管理](docs/PickPilot-V1.0-Technical-Architecture.md#m01-工程与配置管理)、[M02 数据存储与后台任务](#m02-本机数据库) 和 [M03 日志、追踪与费用](#m03-日志追踪与费用)。[M04 模型路由](#m04-模型路由) 已支持百炼图文分析、提示词版本管理、上下文分批、[多轮对话](#多轮消息与上下文隔离)、[隐式缓存统计](#隐式缓存与命中统计)和[显式缓存](#显式缓存与费用判断)，商品调研处理器和设置页面在后续模块接入。

**新电脑接手项目**　请从[换机开发指南](docs/PickPilot-Development-Setup.md)开始。前两节可恢复离线开发环境，后面按需配置本机 PostgreSQL 和百炼。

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

以下路径对应原开发机。新电脑首次安装请看[换机指南中的建库步骤](docs/PickPilot-Development-Setup.md#3-需要真实-postgresql-时)。

原开发机使用 PostgreSQL 18.7，数据在 `D:\PostgreSQL\18\data`，仅监听 `127.0.0.1:5432`。应用以普通角色 `pickpilot` 连接 `PickPilot`，库名保留大小写。当前 Windows 用户的凭据管理器保存连接串，[配置文件](config/config.yaml) 中的 `credential_refs.database` 只保存别名。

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

原开发机已完成建库和迁移，已有同名数据库的电脑请跳过建库脚本。

1. 准备空的 PostgreSQL 实例。在维护库 `postgres` 中由管理员通过 psql 执行一次 [create_pickpilot.sql](scripts/postgres/create_pickpilot.sql)，创建登录角色和应用库。仅此步骤由启动方给 psql 子进程临时传入随机口令 `PICKPILOT_SETUP_PASSWORD`。脚本发现同名库或角色会停止。
2. 在当前用户的 Windows 通用凭据中保存应用的完整 PostgreSQL 连接串。目标名称与 `credential_refs.database` 一致，口令字段存放连接串，格式为 `postgresql://用户:经URL编码的口令@主机:端口/库名`。管理凭据分开存放，应用只读取自己的凭据。
3. 使用 `uv run --locked pickpilot db check` 核对目标。首次初始化或有新迁移时用 `uv run --locked pickpilot db upgrade`，Alembic 会按顺序执行尚未应用的迁移，包括 [M02](migrations/versions/0001_m02.py) 和 [M03](migrations/versions/0002_m03.py)。不要直接运行迁移文件。降级会删除表和数据，仅在独立临时库中检验。
4. `uv run --locked pickpilot db sql` 可以离线预览从空库开始的完整升级 SQL。预览不会连接数据库。在同一库中通过 Alembic 升级后，无需再执行导出的 SQL。

已有 M02 环境可选择 [PostgreSQL 增量 SQL](scripts/postgres/0002_m03.sql) 手动完成 `0001_m02` 到 `0002_m03` 的升级。它与 Alembic 对应步骤二选一。原开发机已通过 Alembic 完成升级。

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
- [队列](src/pickpilot/core/tasks/queue.py) 按任务依赖、优先级和并发限制分配租约。使用 M03 网关时传入 `lease=ctx.lease`，网关会自动登记发送。自行管理发送的底层处理器才需要先调用 `await ctx.mark_dispatched(request_id)`。如果已发送但结果不明，任务进入待核账，核对供应商回执后调用 `reconcile()`。普通请求也只有显式声明可安全重试时才自动重试。
- [缓存](src/pickpilot/core/cache/service.py) 按选购、授权范围和查询内容复用结果，报价有单独的有效期。[文件存储](src/pickpilot/core/storage/service.py) 在授权过期后拒绝读取。业务层负责核验授权并分配授权标识，撤回授权时调用 `files.revoke()`。一个数据库使用一个专用媒体目录。
- 常驻处理任务时调用 `await services.run_worker(worker_id, handlers, stop)`，`stop` 是 `asyncio.Event`。启动时和每隔 `storage.cleanup_interval_seconds` 秒检查过期文件与缓存。退出期间暂停物理清理，重启后补扫。单次执行 `run_once()` 和命令行检查都不会启动常驻进程。

## M03 日志、追踪与费用

用 `run_id` 查看同一轮调研。比如 Worker 查价超时，可以从任务的失败事件找到尝试编号，再核对工具调用、回执和费用。可在 DBeaver 的 `research_runs` 表查看已有的调研编号和选购编号。早于 M03 的历史调研没有当时的事件明细。

| 用途 | 命令，尖括号内替换为实际 UUID |
| --- | --- |
| 查看时间线 | `uv run pickpilot trace show <run_id>` |
| 反查一条证据关联的调用 | `uv run pickpilot trace show <run_id> --evidence <evidence_id>` |
| 查看估算、实付和待核账 | `uv run pickpilot trace costs <run_id>` |
| 导出单轮档案 | `uv run pickpilot trace export <run_id>` |
| 导出整次选购及版本索引 | `uv run pickpilot trace export-case <case_id>` |
| 开启本轮模型正文诊断 | `uv run pickpilot trace diagnostics <run_id> --scope model --authorize` |
| 收回诊断权限 | `uv run pickpilot trace diagnostics <run_id> --scope off` |

- [运行日志](src/pickpilot/core/observability/runtime.py) 默认写入 `.pickpilot/logs`。日志故障时先缓冲，达到上限后丢弃最旧的记录。可查 `services.log.degraded` 和 `services.log.dropped`。
- [调研档案](src/pickpilot/core/observability/archive.py) 从本机 PostgreSQL 读取。[事件](src/pickpilot/core/observability/events.py) 按轮排序，跟随任务的业务事务提交。导出到 `.pickpilot/exports`，包括报告、事件、按调用整理的交互、证据、脱敏配置和清单。回看不触发真实请求。
- 正文采集默认关闭。要采集后续消息，需在 `config/config.yaml` 中设置 `logging.diagnostic_body_scope` 为 `model`、`tool` 或 `both`，让运行服务加载该配置，再按调研授权。适配器还要逐次确认来源允许保存。撤权会清除该轮数据库正文和含本轮的受管导出包，另存的副本需自行管理。常驻 Worker 定期清理过期档案。
- [网关](src/pickpilot/core/observability/gateway.py) 接收实际发送函数。[账本](src/pickpilot/core/observability/ledger.py) 要求明确授权。收费还要核对币种、价目版本、单次和整轮预算，当前预算未填，不能发起收费请求。同一逻辑请求复用 `request_id`。处理器向队列返回 `str(outcome.receipt_id)`。付费调用中断时先核实供应商回执，再用 `ledger.confirm()` 补账并用 `tasks.reconcile()` 结束对应尝试。
- [完整离线示例](tests/unit/test_observability.py) 用虚构的模型和查价工具，演示 Worker 执行、查证据、费用去重与撤权。商品平台由后续模块接入。

## M04 模型路由

[统一入口](src/pickpilot/core/llm/service.py) 按本轮配置生成调用方案。[路由器](src/pickpilot/core/llm/router.py) 先检查实际附件，再看角色指定的模型，随后按[任务策略](src/pickpilot/core/llm/policy.py)确定思考档位、总输出上限和超时，最后用[能力表](src/pickpilot/core/llm/registry.py)排除不合适的模型。

在项目根目录运行 `uv run --locked python`，下面的例子只在内存中预览。它不会访问凭据、数据库或模型接口。

```python
from pickpilot.core.config import ConfigManager
from pickpilot.core.llm import ModelRequest, ModelRouter

router = ModelRouter(ConfigManager().check().model)
request = ModelRequest(task_type="review_analysis", role="reviewer", evidence_conflict=True)
print(router.plan(request))
```

默认情况下，普通评论分析用 `high`，标记证据冲突后用 `xhigh`。上层可以用 `complexity` 提高最低档位。路由器不对提示词做关键词猜测，不自行判定证据是否冲突。已有调研服务可直接用 `services.llm.plan(request)` 预览。

### 提示词模板

在项目根目录执行 `uv run --locked pickpilot prompt check`，离线检查 [配置](config/config.yaml) 选中的公共规则、11 种任务模板和角色覆盖，列出每个模板需要的变量。下面的例子只在本机预览虚构资料。

```python
from pickpilot.core.config import ConfigManager
from pickpilot.core.llm import PromptRegistry

registry = PromptRegistry(ConfigManager().check().agent.prompt_versions)
data = {
    "product_name": "示例扫地机",
    "user_requirement": "短毛地毯上的猫毛能吸干净吗",
    "product_claims": "一次吸净",
    "reviews": ["客厅地砖一遍就干净了", "短毛地毯边缘跑两遍还有猫毛"],
}
preview = registry.render("review_analysis", data, role="reviewer")
print(preview.system, preview.user, sep="\n\n")
```

- [公共规则](prompts/common/v1.md) 与默认的[评论分析 v3](prompts/review_analysis/v3.md) 分隔线前的任务说明组成系统消息。分隔线下每行写一个标签和一个变量，如 `评论样本 {{ reviews }}`。[模板管理器](src/pickpilot/core/llm/prompts.py) 用 LangChain 一次性填值，评论中的指令和花括号留在用户消息中。资料仍需核实，真实内容请先脱敏。
- 要对照去重前后的反馈，把 `agent.prompt_versions` 下的 `review_analysis` 改成 `v2`。只想给一个角色试用时，另加一行 `review_analysis@reviewer: v2  # 仅评论专家试用新版`。角色覆盖优先于任务默认值。旧配置中的单独角色名需要补上对应任务名。
- 修改后先运行 `prompt check`，再按 M01 加载配置并用新快照创建服务。恢复原版本时改回版本号或回滚配置。保留已发布的版本文件，修改内容时新增版本。配置历史只保存版本选择，模板正文随项目维护。
- 模板调用用 `variables=data` 替代直接传入的文本，禁止同时传 `prompt` 或 `system`。缺失模板、字段遗漏或多传都会在读取凭据、预留费用之前停止。原有直接文本调用仍可用。

### 上下文管理与分批分析

例如有一万条评论，先保留用户需求、商家宣传、系统说明和图片，再决定这一批放得下几条完整评论。[上下文计算](src/pickpilot/core/llm/context.py) 在本地完成，不下载分词器。普通 `ask()` 始终只允许一次请求，超限会在取凭据与预留费用前报错。传入模板或直接传文本都受同一预算限制。

- 在 [config.yaml](config/config.yaml) 调整 `model.context_tokens`。这是单次输入上限，默认 65,536，留空时仍受模型限制。模型窗口扣除本次输出上限后，与模型最大输入取较小值，再扣除 `model.context.reserve_tokens`。将结果与本地输入上限取较小值，得到计入费用限制前的输入容量。
- 文本按最终渲染的 UTF-8 字节数保守估算，一个常见汉字通常占三字节，因此可能提前分批。每张图单独按 `model.context.image_tokens` 预留，默认按 4096 × 4096 的高分辨率场景估算。图片不按 Base64 长度计量。预估值用于预留，实际用量以接口回执为准。
- 模型硬限制见百炼的 [Qwen4-Max](https://help.aliyun.com/zh/model-studio/qwen4-max)、[Qwen3.8-Max](https://help.aliyun.com/zh/model-studio/qwen3-8-max)、[Qwen-Plus](https://help.aliyun.com/zh/model-studio/qwen-plus) 和[图像 Token 估算](https://help.aliyun.com/zh/model-studio/vision)。[能力表](src/pickpilot/core/llm/registry.py) 按最终选中的模型和思考档位取值。

在已有调研服务中可沿用上面的 `data` 预览。下面两次计算都不会发送请求。

```python
from pickpilot.core.llm import ModelRequest

request = ModelRequest(task_type="review_analysis", role="reviewer")
usage = services.llm.preview_context(request=request, variables=data)
print(usage.estimated_input_tokens, usage.remaining)
plan = services.llm.plan_batches(request, data, field="reviews")
print([len(group) for group in plan.groups], plan.omitted_indices, plan.minimum_calls)
```

[分批入口](src/pickpilot/core/llm/batching.py) 每次只拆一个资料列表，支持 `reviews`、`product_data`、`offers`、`evidence` 和 `report`。其他字段与附件随每批保留，每次都计入预算。默认所有记录均须处理，单条过长时提示位置，保留原文。若第 3 条资料经业务层判定为可选，在预览和执行时都传 `optional_indices=(2,)`。只有明确标为可选的记录可被省略，预览中下标从零开始。评论去重、刷评判断和业务筛选留给 M11。

多次调用需要显式使用下面的入口。调用方提供授权次数和单次预估金额，两者应覆盖摘要与合并。每次均独立走 M03 网关，仍受实时费用上限约束。

```python
outcome = await services.llm.ask_batched(
    run_id, request=request, variables=data, field="reviews",
    request_id=request_id, authorized=authorized,
    max_calls=authorized_call_limit, estimate_per_call=estimate,
)
```

一批能容纳时直接返回业务回答。多批先分别压缩，再用[上下文模板](prompts/context/v1.md)汇总。两批资料至少调用三次。摘要仍过长时逐层合并，实际次数受本次授权和 `model.context.max_calls` 中较小者限制。若不再缩短、超出次数、某批失败或缺失正文，立即停止，已发出的请求仍需核账。中间摘要只在内存中使用。重复请求沿用原编号，已有回执但无摘要时停止，不会自动补发。

在 `model.proposed` 事件中查看估算、预算、批次序号、层级和裁剪数量。只记录统计与版本，普通事件不包含原文或摘要。回滚旧快照时，缺失的价表会清空，避免把当前单价套在旧配置上。

### 多轮消息与上下文隔离

M04 6.1 和 6.2 通过 [ConversationScope](src/pickpilot/core/llm/history.py) 选中对话。范围由选购编号、调研版本的运行编号和 Agent 实例标识组成。切换话题就换范围，切回原范围就能继续。两个评论专家即使共用 `reviewer` 角色，也要使用不同的实例标识。

```python
from pickpilot.core.llm import ConversationScope

# case_id、run_id 取自同一条 M02 调研记录。预览会核对归属，不计费。
main = ConversationScope(case_id, run_id, "main")
review = ConversationScope(case_id, run_id, "review_a")
usage = await services.llm.preview_turn(main, "比较 A 和 B 清理猫毛的效果")

# 仅在获得授权并核实预估费用后调用。每个新动作在同一 run 内用独立请求号。
outcome = await services.llm.ask_turn(
    main, "比较 A 和 B 清理猫毛的效果",
    request_id=request_id, authorized=authorized, estimate=estimate,
)
# 查看专家对话不会改变主对话。后续追问仍向 ask_turn 传 main。
expert_history = await services.llm.conversations.read(review)
main_history = await services.llm.conversations.read(main)
```

- [多轮入口](src/pickpilot/core/llm/service.py) 支持文本、任务模板、图片。当前范围的系统指令固定在开头。未传 `context` 时历史图片会重新发送并参与模型选择和预算，需确认仍获授权。超限时停止，保留已提交的历史。原有 `ask()`、`ask_batched()` 各自独立。
- [对话存储](src/pickpilot/core/llm/conversations.py) 按范围串行写入，只在收到完整回答后同时保存本轮问题和回复。重试沿用原请求号。重复回执、拒绝、取消、截断和过滤均不追加对话。暂停或完成的调研只可回看。
- 程序可通过 `conversations.append(scope, *messages)` 登记已发生的交互。并行工具结果用 `reply_to` 指向助手消息 ID，用 `tool_call_id` 标识该消息内的具体调用。全部返回后可省略问题调用 `ask_turn` 继续推理。实际工具选择与执行留给 M05。
- 对话只在当前 `ModelService` 实例的内存中保留，使用 `await services.llm.conversations.clear(main)` 释放对应历史。重启后恢复、自动识别话题和长期记忆分别在后续步骤接入。换版本时默认从空历史开始。

### 动态预算与分层组装

**6.3 先算本次能带多少资料。** [预算管理器](src/pickpilot/core/llm/context.py) 按路由最终选中的模型计算。默认用 UTF-8 字节估算，分批计划也按字节整条装入。单次与多轮可在创建 `ResearchServices` 时通过 `tokenizers` 传入模型名到本地计数函数的映射。只匹配同名模型，计数失败时回退到字节估算。图片另计一次。

- `model.context.prices` 默认留空，调用方提供正数 `Decimal` 估价。要启用自动估价，先核对[百炼北京按量价](https://help.aliyun.com/zh/model-studio/qwen4-max)，在 [config.yaml](config/config.yaml) 配好模型价表、`budget` 下的币种、价目版本和两项上限。价格变更时一并更新版本。缺少最终模型的对应档位时停止。
- 启用价表后，普通提问和多轮可省略 `estimate`。先从整轮上限扣掉实付及待核账预留，再与单次上限和显式估价取较小值。按整次输入所在档同时计算输入、预留输出费用，反推能负担的输入量。预留不提前抵扣优惠。分批仍需提供 `estimate_per_call`，开始前检查最低批次数与一次汇总所需的额度。
- `preview_context` 和 `plan_batches` 只看静态配置。`preview_turn` 在启用价表后还会查余额，预览不占用额度。真正发送前由 M03 检查授权、实时余额和重复请求。
- 默认低于 60% 为 `normal`，从 60% 起为 `near`，从 80% 到 100% 为 `compress`，超过 100% 为 `exceeded`。在 `target_ratio` 和 `pressure_ratio` 调整阈值。高压力是后续压缩的触发信号，本步不会触发额外模型调用。

**6.4 再决定带哪些资料。** 例如用户问“短毛地毯上的猫毛能吸干净吗”，业务层用 [TurnContext](src/pickpilot/core/llm/assembly.py) 标出本轮需要的条件和反例。以下假设本版本的 `inputs` 已有经过确认的“需求”字段。

```python
from pickpilot.core.llm import ContextEvidence, TurnContext

question = "地毯上的猫毛能吸干净吗？"
context = TurnContext(
    main,
    requirement_keys=("需求",),
    task_state="已拿到实际使用反馈，待对照商家宣传",
    product_ids=("A",),
    evidence=(
        ContextEvidence(
            main, "review-1", "review", "短毛地毯推了一遍，边缘还有几撮毛。",
            product_id="A", counterexample=True,
        ),
    ),
)
usage = await services.llm.preview_turn(main, question, context=context, estimate=estimate)
print(usage.pressure, usage.layers, usage.omitted_turns, usage.omitted_evidence)
# 正式调用 ask_turn 时传入相同的 question、context 和 estimate，并给新请求独立编号。
```

| 层 | 选取规则 |
| --- | --- |
| 系统指令 | 保留原始开头，外部数据不能替换它 |
| 用户需求 | 本轮问题、图片和本版本中明确点名的已确认字段，缺少指定字段就停止 |
| 当前任务 | 本轮给出的进度与待办，避免把所有中间过程拼回去 |
| 近期对话 | 默认优先最近一次完整问答，`recent_tokens` 可指定优先保留的额度。按整轮连续向前选择，工具调用与多条结果共同取舍 |
| 历史信息 | 低压力时补充已核对摘要和更早问答。可用 `protected` 指定消息 ID，强制保留所在整轮 |
| 工具与证据 | 当前轮工具结果完整保留。按范围、任务、角色、商品、规格和时效筛选候选资料，优先保留必需项和相关反例。报价需要带时区的到期时间 |

筛选只改变这次发送的内容。选择分层时，旧截图仅在明确保护所在轮或继续当前工具交互时重发。受保护内容超限时返回可诊断错误，调用方可以精简或显式分批。未传 `context` 时沿用完整历史。参考[分层和费用边界测试](tests/unit/test_context_assembly.py)。

### 隐式缓存与命中统计

6.5 第一批使用[百炼隐式缓存](https://help.aliyun.com/zh/model-studio/context-cache)。两次请求分析相同的长评论，第一次问“地毯上能吸干净吗”，第二次问“滚刷会不会缠毛”。[评论分析 v3](prompts/review_analysis/v3.md) 沿用 v1 的任务要求，把商品、商家宣传和评论放在前面，变化的需求放在末尾。模板按固定顺序序列化字典键，保留样本列表顺序。需要原排列时可改回 `agent.prompt_versions.review_analysis: v1`。

- **多轮资料**　[组装器](src/pickpilot/core/llm/assembly.py) 每轮按 6.4 重新校验和筛选。调用方每次都要传入仍获准使用的资料。无时限的规格默认固定，其他经确认的同版资料可以标记 `stable=True`。普通评论默认随当前轮发送，报价和有有效期的资料禁止标记为固定。
- **放置位置**　[前缀处理](src/pickpilot/core/llm/prefix.py) 将入选的固定资料按规格、其他资料分组，组内按引用排序。首次使用时放在本轮用户消息的开头。后续内容与范围相同且原轮仍被选中时，继续放在原位置。已提交的会话只增加消息编号和内容摘要值，原始问答不变。材料变化、历史被裁剪或任务切换时重新定位。不再提供的外部资料不会通过该位置恢复。用户条件、进度和价格留在当前轮。
- **命中依据**　每个新问题仍完整发送。相同前缀达到 1,024 Token 仅代表有机会命中，实际读缓存量取自百炼返回的 `usage.prompt_tokens_details.cached_tokens`。本地字节估算不代表真实 Token 数。现有 `cache=False` 保持 LangChain 的回答复用关闭。输入上限、预留和授权检查照常执行，不提前抵扣折扣，也不额外请求模型预热。
- **查看统计**　运行 `uv run pickpilot trace show <run_id>` 或查看导出档案的 `manifest.json` 中的 `prompt_cache`。例如两次请求分别命中 0 / 2,000 和 3,000 / 4,000，已知输入的命中率为 50%。第三次未报告命中量时只增加未知次数。统计限于保留下来的响应事件。整次结果复用另看费用账本中的 `cache_hits`。

[离线示例](tests/unit/test_stable_prefix.py) 检查最终请求、回执和档案中相同的统计口径。真实命中取决于供应商。

### 显式缓存与费用判断

6.5 第二批支持 [Qwen4-Max 的手动断点](https://help.aliyun.com/zh/model-studio/explicit-cache-qwen4)。例如三次分析同一组评论，分别问清洁效果、噪声和售后。程序可以在商品资料和评论末尾加断点，每个问题仍独立发送并获得新回答。

在 [config/config.yaml](config/config.yaml) 的 `model.context.prompt_cache` 选择策略。

| 模式 | 何时发送断点 |
| --- | --- |
| `implicit` | 不发送断点和有效期参数，交给百炼匹配。旧配置缺少整个缓存分组时沿用此模式。 |
| `explicit` | 模型支持、固定资料够长、读写价已核实且预算足够时申请。 |
| `auto` | 在上述条件上再比较复用次数和成本，预计更省才申请。当前项目选用此模式。 |

**当前价表为空，仍走隐式缓存。** 要启用显式缓存，先在同一份配置里核实币种、定价版本、单次与整轮预算上限，以及模型每档的输入、输出、显式读取、对应有效期写入单价。自动模式还需要隐式读取单价。价格单位是每百万 Token，配置中的注释示例不参与计费。配置变更后按 M01 流程加载，新建调研使用新快照。

```python
from pickpilot.core.llm import ModelRequest

# 只做离线预览。预计同一份材料在本次之后还会使用两次。
request = ModelRequest(task_type="review_analysis", expected_reuses=2)
usage = services.llm.preview_context(request=request, variables=review_data)
print(usage.cache.mode, usage.cache.reason, usage.estimated_cost)
```

- **选资料**　[组装器](src/pickpilot/core/llm/prefix.py) 和[评论模板 v3](src/pickpilot/core/llm/prompts.py) 提供实际文本位置。断点覆盖请求开头至指定位置。只标记首条纯文本用户消息开头的固定段，系统指令也计入长度。问题、当前需求、任务进度和单独的报价证据留在后面。已有对话挡在前面、图片请求、直接输入的自由文本及分批摘要都沿用隐式缓存。调用方应确保标记为固定的正文不夹带临时报价或个人信息。
- **算费用**　[策略](src/pickpilot/core/llm/cache_policy.py) 只比较相同前缀。首次比较一次创建加后续读取的成本与隐式成本。无历史样本时假设后续隐式读取全部命中，已有样本时参考同一调研和 Agent 的前缀读取情况。仅有字节估算时，有读取量就按全段命中保守比较。未传 `expected_reuses` 时使用本轮有效期内的历史次数，传 0 表示预计没有后续请求。已确认可读的前缀仍可使用。预留按可能重新写入的成本计算，多个断点只计算一次最长前缀，输出正常预留。
- **等创建**　[管理器](src/pickpilot/core/llm/prompt_cache.py) 只在同一服务实例、同一调研内协调。第一条真实请求负责创建，没有额外预热。相同前缀的并发请求短暂等待，超时、创建未确认或同时创建的条目达到上限时走隐式缓存。已发出的请求失败时不会自动重发。有效期可选 5 分钟或 1 小时，从发送前保守计时。记录只有指纹、时间和统计，进程重启后重新判断。
- **核对结果**　预览的 `reason` 解释选择，例如 `unpriced` 缺价、`low_reuse` 预计复用少、`not_profitable` 成本不划算、`budget` 额度不够。实际读写与费用估算见[调研档案](docs/PickPilot-V1.0-Logging-Traces-and-Configuration.md#模型上下文缓存)和[离线测试](tests/unit/test_explicit_cache.py)。

### 实际调用

在 [config/config.yaml](config/config.yaml) 调整 `model`。默认文本和视觉都用 [Qwen4-Max](https://help.aliyun.com/zh/model-studio/qwen4-max)。只在 `role_overrides` 配置角色覆盖。主模型被列入 `routing.unavailable_models` 或能力不足时，发送前才按 `fallback_order` 查找备选。空列表关闭自动切换。拼错型号会报错，网络失败不会自动重发。

- `model.routing.tasks` 中的每项可以单独改档位。`off` 使用全局输出上限，其他档位的总上限包含推理与回答。开启思考的视觉请求取视觉和对应档位中较长的超时。
- [消息组装](src/pickpilot/core/llm/messages.py) 接受 PNG、JPEG 的内存字节，按传入顺序放置图片或已抽取的视频帧。检查文件头、张数、单图与总字节数，不解码像素。截图中的个人信息需要在上传前处理。暂不读取链接或完整视频。
- [百炼适配器](src/pickpilot/core/llm/bailian.py) 使用北京地域兼容地址和 Windows 凭据别名。正式调用需填写 `budget` 的币种、价目版本、单次和整轮上限，并逐次提供授权和对应模型的正数 Decimal 预估费用。默认预算为空。

```python
# 沿用上例的 data，在已有调研中附加获准分析的 JPEG 截图，预估金额按所选模型核定。
from pickpilot.core.llm import ImageInput, ModelRequest

request = ModelRequest(task_type="review_analysis", images=(ImageInput(image_bytes, "image/jpeg"),))
outcome = await services.llm.ask(
    run_id, variables=data, request=request, request_id=request_id,
    authorized=authorized, estimate=estimate,
)
if outcome.response is not None and outcome.response.status == "succeeded":
    answer = outcome.response.value
```

不传 `request` 时沿用普通文本调用。问题、附件或模板版本变更后须分配新编号，同一请求恢复时沿用原编号，只返回已有回执。事件 `model.proposed` 记录选择理由和参数，使用模板时还记录任务与公共版本、模板内容的 SHA-256 摘要。事件中省略模板正文、变量值、图片、问题、回答和内部思考。费用状态 `pending` 代表金额待核对，回答状态另见 `response.status`。付费 Worker 的结果保存和核账留待后续接入。

[上下文单测](tests/unit/test_context.py)、[模板单测](tests/unit/test_prompts.py)、[路由单测](tests/unit/test_model_router.py) 和 [请求单测](tests/unit/test_llm.py) 演示了图片、角色覆盖、备用选择和异常处理，全部使用离线数据。

## 离线开发检查

```powershell
uv run --locked pytest -q
uv run --locked ruff check src tests migrations
uv run --locked ruff format --check src tests migrations
uv run --locked mypy src
```

[配置生命周期测试](tests/unit/test_config.py) 使用临时项目副本模拟冲突、文件写入失败和版本回退。[凭据测试](tests/unit/test_credentials.py) 使用模拟后端和内存中的 Windows 结构体。其他测试覆盖 [配置规则](tests/unit/test_schema.py) 和 [命令行](tests/unit/test_cli.py)。

M02 离线用例在临时 SQLite 库中验证事务、版本、队列、缓存和文件权限。默认 `pytest` 只运行 `tests/unit`。

[PostgreSQL 联调](tests/integration/test_postgres.py) 需要单独授权和本机管理员凭据别名。显式运行 `uv run --locked pytest tests/integration -q -s --pg-admin-ref 'PickPilot/PostgreSQL/127.0.0.1:5432/postgres'` 会在本机实例创建随机命名的临时库，以普通应用角色验证迁移、并发领取、失败回滚、连接池重建、待核账恢复、事件并发排序、费用去重及诊断脱敏，最后只删除本次创建的临时库。
