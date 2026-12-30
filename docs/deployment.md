# 本地运行与 API 部署

[返回首页](../README.md) · [交互演示](demo.md) · [测试与实验](evaluation.md)

## 选择运行方式

| 方式 | 依赖 | 能做什么 | 验证范围 |
| --- | --- | --- | --- |
| 本地完整环境 | [requirements.txt](../requirements.txt) | MCP、终端、HTTP、测试、评测和可选模型问答 | Windows、Python 3.12.3、SQLite 3.45.1，安装 118 项固定版本依赖 |
| 本地 API 环境 | [requirements-api.txt](../requirements-api.txt) | 建库、管理模拟账户、启动 HTTP | Windows 独立环境安装 21 项依赖，按构建白名单启动服务 |
| Docker Compose | [Dockerfile](../Dockerfile)、[compose.yaml](../compose.yaml) | 独立 HTTP 后端与命名卷 | 已检查配置及文件集合，Linux、构建、权限和卷持久化待实机验证 |

完整环境包含 API 子集，依赖数量不含安装工具 pip。两种环境均可在没有 Git 元数据、模型密钥和上游源码目录的情况下运行离线功能。Windows 完整环境已用空缓存从 PyPI 安装，验证时 pip 24.0 启用了系统证书信任库（`PIP_USE_FEATURE=truststore`）。独立 API 环境的验证使用了缓存。

本机已执行依赖检查、SQLite 探测、无交互初始化及离线测试。交互式密码输入、浏览器操作、在线调用与容器步骤仅提供操作说明。

[Windows 离线工作流](../.github/workflows/tests.yml)在 `push` 和 `pull_request` 时运行。首次提交 `8e9768e` 对应的 `Offline tests` 在 GitHub Actions 上运行成功，用时 2 分 56 秒。文档中的 pytest 数量来自本地测试，后续提交状态以 [Actions 运行记录](https://github.com/ContinueGoShopping/expense-review-agent/actions/workflows/tests.yml)为准。

### Windows PowerShell

在项目根目录运行。首次创建时使用 Python 3.12。项目依赖 SQLite 的 STRICT 表、生成列、JSON 函数、外键和 RETURNING，先运行实际能力探测。

```powershell
$env:PYTHONUTF8 = '1'
if (-not (Test-Path -LiteralPath .\.venv)) { py -3.12 -m venv .venv }
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r requirements.txt
& $py -m pip check
& $py -m scripts.check_sqlite
```

如果已有 uv 和完整缓存，可将安装命令换成以下离线命令。缓存不全时需要通过可信包源补齐相同版本。

```powershell
uv --no-config --offline pip install --python $py --link-mode copy --index-url https://pypi.org/simple -r requirements.txt
```

只需运行 HTTP 时，另建独立环境。`init` 需要交互终端，按提示为四个模拟账户设置独立密码。单独执行 `init-db` 可只建库和生成签名密钥。下面的端口与完整演示冲突时，请先停止其中一项或换端口。

```powershell
$env:PYTHONUTF8 = '1'
if (-not (Test-Path -LiteralPath .\.venv-api)) { py -3.12 -m venv .venv-api }
$api = '.\.venv-api\Scripts\python.exe'
& $api -m pip install -r requirements-api.txt
& $api -m pip check
& $api -m scripts.check_sqlite
$env:EXPENSE_DATA_DIR = Join-Path (Get-Location).Path ('.runtime\api-' + [guid]::NewGuid().ToString('N'))
& $api -m scripts.service_setup init
& $api -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

在第二个窗口执行 `Invoke-RestMethod http://127.0.0.1:8000/health`。服务正常时 `status` 为 `ok`。全新 API 库没有待处理的复核，HTTP 无创建复核入口。要演示员工发起、财务处理和跨协议回查，请使用[完整环境](demo.md)。

## 数据目录与配置

`EXPENSE_DATA_DIR` 在导入数据库模块时从进程环境读取。请在启动前设置绝对路径。HTTP 和统一演示命令必须使用同一个目录。未指定时沿用 `.runtime/day05`，便于继续访问旧库。独立的 `app.database`、`scripts.batch_agent` 和 `scripts.review_host` 演示使用各自约定的样例库，不能用来查询统一入口新建的记录。

| 文件 | 用途与处理 |
| --- | --- |
| `claims.sqlite3` | 业务数据、账户、授权范围与人工处理记录。新库初始化为 2 名员工、5 个批次、9 张申请 |
| `jwt.key` | 本地随机生成的签名密钥。重复初始化保留原值，丢失后旧令牌无法继续使用 |
| `claims.sqlite3.receipts/` | 按用户保存恢复编号与原业务键。恢复时保留与数据库对应的目录 |
| `events.jsonl`、`server.jsonl` | 受控字段的事件日志及轮转文件，供本机排查 |
| `.runtime/evaluation/` | 项目根目录下的本次评测输出，独立于服务数据目录 |

初始化遇到受支持的旧表结构时会在同目录先备份再执行迁移。操作已有库前应停止写入并确认有可恢复副本。请限制数据目录的本机访问权限，不要分发运行目录、日志、密钥、回执、真实配置或虚拟环境。

## 可选在线问答与实验

只有准备好发送**模拟问题与工具结果**并接受模型用量后再执行。离线演示不需要创建 `.env`。不要在终端命令、聊天问题或提交文件中填写真实业务资料和密钥。

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

用本地编辑器在 `.env` 内填写 `ZHIPU_API_KEY`。进程变量优先于同名配置项。[在线配置](../scripts/settings.py)将服务地址限定为模板中的智谱通用接口。问答命令需要先在同一窗口指定演示库并完成初始化。

```powershell
$py = '.\.venv\Scripts\python.exe'
$env:ZHIPU_MODEL = 'glm-4.5-flash'
& $py -m scripts.demo chat --online --user U1
```

例如询问「B001 哪些单据缺材料或凭证重复？」。每题独立，最多 3 轮，Agent 执行超时 90 秒，单次会话最多 10 次模型请求。输入 `exit` 结束。模型只能使用三项只读工具。

终端分开显示模型回答与宿主提示。宿主根据调用 ID、对象编号和服务事件列出本轮关联成功的只读查询，无法匹配时会提示业务事实未经核验。查询已有复核记录只反映历史状态。即使模型声称已提交，本轮问答也没有执行提交或财务复核。请以实际提交回执为准，或用 `scripts.demo check` 核验材料、`scripts.demo status <复核编号>` 查询状态。

重新采样[在线实验](evaluation.md)会额外发起请求。仅查看历史结果时使用 `--summary`。如需采样，可选 `agent`、`prompt` 或 `all-online`。单进程请求预算为 1～50，预算耗尽时后续题目标为阻塞。

```powershell
& $py -m evaluation.runner --mode all-online --online --budget 50
```

独立的 `scripts.model_probe`、`scripts.function_calling_probe` 是在线探测脚本，运行会尝试访问模型服务。它们不属于离线验收步骤。

## Docker Compose 操作手册（待实机验证）

环境需要支持 Linux 容器的 Docker Engine 与 Compose v2。镜像设计为单个 Uvicorn worker、UID/GID 10001、容器内监听 `0.0.0.0:8000`。宿主仅映射到回环地址。[构建白名单](../.dockerignore)仅放行 API 依赖、服务和初始化所需文件，镜像不含 MCP、nanobot 或模型 SDK。

以下命令供具备 Docker 的环境验证，使用空密钥模板避免 Compose 自动读取本机模型配置。在同一目录、同一 Compose 项目下执行。首次启动前先交互初始化命名卷。

```powershell
docker compose --env-file .env.example config
docker compose --env-file .env.example build api
docker compose --env-file .env.example run --rm api python -m scripts.service_setup init
docker compose --env-file .env.example up -d api
docker compose --env-file .env.example ps
docker compose --env-file .env.example exec api id
Invoke-RestMethod http://127.0.0.1:8000/health
```

等待健康检查通过，核对进程身份。在 Swagger 登录 U1，读取 BX101 的版本，修改金额并记录返回的新版本。数据、签名密钥和日志应保存在挂载到 `/data` 的 `expense-data` 命名卷中。

```powershell
docker compose --env-file .env.example restart api
docker compose --env-file .env.example ps
docker compose --env-file .env.example down
docker compose --env-file .env.example up -d api
docker compose --env-file .env.example ps
```

分别在重启与重建后等待服务恢复，用相同账户重新登录并检查 BX101 的金额和版本。保留卷，避免使用删除卷的选项。不要将现有 Windows 数据目录直接挂载进容器。配置检查无法替代这些实机步骤。

## 常见问题

| 现象 | 排查方法 |
| --- | --- |
| 提交被取消 | 在真实终端核对批次与完整确认短语。管道输入、重定向输出或超过 60 秒都会取消 |
| 登录失败但健康检查正常 | 检查是否仅运行了 `init-db`。在相同目录执行交互式 `init` 补账户 |
| 财务看不到新记录 | 核对两个窗口的数据目录、员工归属与财务授权，确认使用本地同一库 |
| 终态或版本冲突 | 重新读取详情，区分材料版本和复核版本。不要覆盖先完成的处理意见 |
| SQLite 忙或响应中断 | 等待写事务释放，优先按原编号查结果。不要通过删除库、日志或回执解锁 |
| Swagger 页面空白 | 检查 `/health` 和 `/openapi.json`，或使用本机协议测试绕过浏览器静态资源 |
