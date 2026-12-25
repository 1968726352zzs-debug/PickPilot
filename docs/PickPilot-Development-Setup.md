# PickPilot 换机开发指南

**想继续开发 M04，完成第 1、2 节即可。** 本文以 Windows、PowerShell 和 `D:\PickPilot` 为例。第 3 节配置真实数据库，第 4 节配置付费模型，按需要执行。默认单元测试只用临时 SQLite 和模拟接口。

## 1. 安装工具，取回代码

已有 Git 和 uv 可跳过安装。新电脑有 WinGet 时，打开 PowerShell 执行以下命令。没有 WinGet 时可用 [Git for Windows](https://git-scm.com/install/windows) 和 [uv 安装说明](https://docs.astral.sh/uv/getting-started/installation/)。

```powershell
winget install --id Git.Git -e --source winget
winget install --id astral-sh.uv -e --source winget
```

重新打开 PowerShell。以下命令适用于新电脑上还没有项目目录的情况。安装目录可换，后续命令都在项目根目录执行。

```powershell
git --version
uv --version
git clone --branch main https://github.com/1968726352zzs-debug/PickPilot.git D:\PickPilot
Set-Location -LiteralPath 'D:\PickPilot'
git status --short --branch
git log -1 --oneline
```

如果已有项目，跳过克隆，进入项目根目录后先核对 `git status`、`git remote -v` 和当前分支。仅在工作区干净、当前分支是 `main` 且远端正确时执行 `git pull --ff-only origin main`。有本地改动时先妥善保留，避免覆盖。

## 2. 恢复环境，确认开发进度

[项目约束](../pyproject.toml)指定 Python 3.12。用 [uv 安装 Python](https://docs.astral.sh/uv/guides/install-python/)，并按 [uv.lock](../uv.lock) 重建项目的 `.venv`。[锁定同步](https://docs.astral.sh/uv/concepts/projects/sync/)会检查锁文件，首次安装需要联网。每条命令成功后再执行下一条。

```powershell
Set-Location -LiteralPath 'D:\PickPilot'
$env:PYTHONUTF8 = '1'
uv python install 3.12
uv sync --locked
uv run --locked python --version
uv run --locked pickpilot config check --pending
uv run --locked pickpilot prompt check
uv run --locked pytest -q
```

| 看到的结果 | 说明 |
| --- | --- |
| Python 3.12.x，配置校验通过 | `--pending` 会列出未启用功能的空值，可先保留。 |
| 提示词检查通过，含 `review_analysis v3` | [模板](../prompts/review_analysis/v3.md)和当前配置匹配。 |
| 单测无失败 | M04 6.5 第二批交付时共 606 项通过。后续以当前分支测试为准。 |

**接下来从哪里开始**　[技术架构](PickPilot-V1.0-Technical-Architecture.md)已推进到 M04 6.5 第二批。M01 配置、M02 存储和任务、M03 日志与费用已接入。M04 已支持模型路由、提示词、多轮上下文、预算、分层组装、隐式和显式缓存。下一步讨论长对话压缩与恢复。

- 编辑器打开仓库根目录，Python 解释器选择 `.venv\Scripts\python.exe`。命令行使用 `uv run`，无需手动激活。直接运行 `uv run --locked pickpilot` 会检查配置，当前还没有可启动的商品对比网页。
- 在 Codex 打开 PickPilot，先读[项目约定](../AGENTS.md)。继续设计新步骤时按约定准备 DSH 与生物项目的只读源码。原机路径分别为 `D:\deepseek-harness`、`D:\生物项目\Bioinformatics-Agent`。新机路径不同时，向 Codex 指明实际目录。它们仅供设计对照，离线测试无需启动这两个项目。
- 从 [ModelService](../src/pickpilot/core/llm/service.py)、[上下文组装](../src/pickpilot/core/llm/assembly.py)和[缓存用例](../tests/unit/test_explicit_cache.py)继续。只复习最近功能可执行 `uv run --locked pytest -q tests/unit/test_stable_prefix.py tests/unit/test_explicit_cache.py`。

可以直接把下面这段话发给新电脑上的 Codex。

> 请先读 AGENTS.md、README.md 和技术架构，核对当前进度。上次完成了 M04 6.5 第二批显式缓存。接下来对照 DSH 和生物项目，先用简单例子讲一下长对话压缩和恢复的方案，等我确认再写代码。

## 3. 需要真实 PostgreSQL 时

**先选一种情况。** 已有 PickPilot 库时跳过建库，直接配置连接并检查版本。新空库从下面第 3.1 节开始。要保留旧调研记录时，先从旧机单独备份并在新机恢复 PostgreSQL 数据和必需的本地文件，再检查版本。Git 只带代码与表结构。

### 3.1 首次创建本机空库

通过 [PostgreSQL Windows 安装页](https://www.postgresql.org/download/windows/) 安装 PostgreSQL 18 和命令行工具。确保本机实例已启动。以下示例使用 `127.0.0.1:5432`，管理员为 `postgres`。安装器已启动服务时无需再用旧机的 `pg_ctl` 命令。

先为普通应用角色 `pickpilot` 准备一份独立随机密码，保存在密码管理器中。进入项目根目录，按安装位置修改第一行。以下脚本仅在新实例执行一次，使用 [psql](https://www.postgresql.org/docs/18/app-psql.html) 运行[建库脚本](../scripts/postgres/create_pickpilot.sql)。第一次输入应用新密码，随后 psql 提示输入管理员密码。

```powershell
$psql = 'C:\Program Files\PostgreSQL\18\bin\psql.exe'
if (-not (Test-Path -LiteralPath $psql -PathType Leaf)) { throw '请修改 psql.exe 路径' }
$setup = [System.Diagnostics.ProcessStartInfo]::new()
$setup.FileName = $psql
$setup.WorkingDirectory = (Get-Location).Path
$setup.UseShellExecute = $false
$setup.Arguments = '-X -W -h 127.0.0.1 -p 5432 -U postgres -d postgres -f scripts/postgres/create_pickpilot.sql'
$password = Read-Host '设置 pickpilot 应用密码' -AsSecureString
try {
    if ($password.Length -eq 0) { throw '应用密码不能为空' }
    # 仅传给这一次 psql 子进程，避免口令出现在命令历史和项目配置中。
    $setup.EnvironmentVariables['PICKPILOT_SETUP_PASSWORD'] = [System.Net.NetworkCredential]::new('', $password).Password
    $process = [System.Diagnostics.Process]::Start($setup)
    $process.WaitForExit()
    if ($process.ExitCode -ne 0) { throw '建库未完成，请先核对本机角色和数据库' }
} finally {
    $setup.EnvironmentVariables.Remove('PICKPILOT_SETUP_PASSWORD')
    $password.Dispose()
}
```

同名角色或库已存在时脚本会停止。若只创建了角色，请先检查建库失败原因，保留已有对象。建库需要连接维护库 `postgres`，不要加单事务选项。

### 3.2 给应用配置连接

打开 **控制面板 → 凭据管理器 → Windows 凭据 → 添加普通凭据**。用运行 PickPilot 的 Windows 用户保存以下内容。程序按 [credential_refs.database](../config/config.yaml) 查找目标，并从密码字段读取完整连接串。

| 字段 | 填写内容 |
| --- | --- |
| Internet 地址或网络地址 | `PickPilot/PostgreSQL/127.0.0.1:5432/PickPilot` |
| 用户名 | `pickpilot` |
| 密码 | `postgresql://pickpilot:<已编码的应用密码>@127.0.0.1:5432/PickPilot` |

替换包含尖括号的占位内容。应用密码只含英文字母和数字时可直接使用，含 `@`、`/` 等特殊字符时先对密码部分做 URL 编码。DBeaver 里单独填写原始密码。**用户名全小写 `pickpilot`，库名为 `PickPilot`。** 若使用其他端口，核对实际连接串和配置中的凭据别名。

### 3.3 核对目标，按需升级

```powershell
uv run --locked pickpilot db check
```

先确认输出为目标数据库和角色。当前迁移与目标均为 `0002_m03` 时已经完成。只有空库或落后于目标的开发库才执行下一组命令。已有数据先备份。

```powershell
uv run --locked pickpilot db upgrade
uv run --locked pickpilot db check
```

升级会依次补齐 [M02](../migrations/versions/0001_m02.py) 和 [M03](../migrations/versions/0002_m03.py)。当前 M04 无新增迁移。`pickpilot db sql` 只预览 SQL。已有 M02 库的[手动增量脚本](../scripts/postgres/0002_m03.sql)是对应升级的替代方案，按上述命令完成后无需另行执行。真实 PostgreSQL 联调会创建临时库，需另行确认范围，见 [README](../README.md#离线开发检查)。

## 4. 需要真实百炼调用时

所有可调参数统一在 [config/config.yaml](../config/config.yaml) 修改。密钥需要在新电脑上重新保存。若要沿用旧机配置历史，先看第 5 节。修改前可执行一次 `uv run --locked pickpilot config reload` 建立本机基线。

1. 用第 3.2 节相同的 Windows 入口添加一条普通凭据。地址填 `credential_refs.bailian` 对应的 `Codex/PickPilot/AliyunBailian/APIKey`，用户名可填 `bailian`，密码字段只放 API Key。
2. 在 `model.base_url` 填写或核对与密钥同属一个北京业务空间的地址，兼容地址以 `/compatible-mode/v1` 结尾。核对文本和视觉模型 `qwen4-max` 的调用权限。
3. 在 `budget` 核实并填写 `currency`、`pricing_version`、`max_cost_per_call` 和 `max_cost_per_run`。当前 `model.context.prices` 为空，普通调用需代码传入正数 `Decimal` 估价。`prompt_cache.mode` 为 `auto`，未配置核实过的读写价时沿用隐式缓存。详见[显式缓存说明](../README.md#显式缓存与费用判断)。
4. 修改后执行 `uv run --locked pickpilot config check --pending` 和 `uv run --locked pickpilot config reload`。真实调用仍需单独授权。海纳、EveryInfra、极媒凭据不影响当前 M04 的离线开发。

## 5. 换机前后核对

- Git 会带走配置文件、锁文件、提示词、代码、测试、迁移和文档。旧机未提交的修改、Windows 凭据、数据库内容、`.pickpilot` 下的配置历史、媒体、日志和导出档案均需单独处理。保留配置历史时同时保留 `history` 与 `versions`，在新机首次 `config reload` 前处理。
- 新开终端若遇到中文编码错误，先执行 `$env:PYTHONUTF8 = '1'`。它只影响当前终端的 Python 编码。若提示模板缺失，核对当前目录和分支。若 `uv sync --locked` 提示锁文件不匹配，先核对 `pyproject.toml` 和 `uv.lock` 是否来自同一提交。
- 日常提交前在项目根目录执行以下离线检查。

```powershell
uv run --locked pytest -q
uv run --locked ruff check src tests migrations
uv run --locked ruff format --check src tests migrations
uv run --locked mypy src
```
