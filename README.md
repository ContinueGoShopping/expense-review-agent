# Expense Review Agent · 基于 MCP 的企业智能报销预审与复核系统

员工可以问「B001 哪几张单据需要补材料？」，也可以直接用命令核验。Python 规则给出逐单证据，员工在终端确认后提交异常批次。财务人员通过 HTTP 接口确认或退回，员工可回查结果、修改材料并重新提交。

本项目用合成数据演示企业报销流程。`REVIEWED` 仅表示模拟人工复核完成，不涉及付款或真实财务审批。**无需模型密钥即可运行预审、提交、复核和测试。**

[无模型演示](docs/demo.md) · [架构与数据一致性](docs/architecture.md) · [HTTP 与 MCP 接口](docs/api.md) · [测试与实验](docs/evaluation.md) · [运行与部署](docs/deployment.md)

**技术栈**　Python 3.12 · FastAPI · MCP（FastMCP）· nanobot · SQLite · Pydantic · JWT · pytest

nanobot 提供 Agent 循环、工具注册与模型适配。本项目自建报销规则、MCP 业务服务、宿主权限控制、财务工作流和评测。

- **读写分离**　[Agent 宿主](scripts/review_agent.py)只向模型注册三项只读工具。员工确认后，[终端宿主](scripts/review_host.py)另启仅提供 `create_review` 的 MCP 子进程。
- **确认绑定材料**　短期授权绑定员工、批次、材料快照与规则版本。[复核服务](app/reviews.py)在 SQLite 写事务内重读材料、校验授权并重新核验异常。
- **重复提交与恢复**　[四列唯一约束](app/database.py)让员工、批次、材料快照和规则版本都相同的提交复用已有记录。回包丢失时，凭发送前保存的恢复编号只读查询原结果。
- **跨协议验证**　[联动测试](tests/test_http_workflow.py)启动真实 MCP 与 Uvicorn 进程，模拟员工确认，验证 MCP 提交、HTTP 复核、状态回查和数据库记录一致。

## 从一个批次开始

在项目根目录打开 Windows PowerShell，使用 Python 3.12。首次安装需要访问包源或已有依赖缓存。以下命令给本次演示创建独立数据目录，避免复用旧记录。

```powershell
$env:PYTHONUTF8 = '1'
if (-not (Test-Path -LiteralPath .\.venv)) { py -3.12 -m venv .venv }
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r requirements.txt
& $py -m pip check
& $py -m scripts.check_sqlite

$env:EXPENSE_DATA_DIR = Join-Path (Get-Location).Path ('.runtime\demo-' + [guid]::NewGuid().ToString('N'))
& $py -m scripts.demo init-db
& $py -m scripts.demo list --user U1 --batch B001
& $py -m scripts.demo check --user U1 --batch B001
```

新库中，U1 的 B001 有 **4 张申请，合计 28,000 分**。核验返回 3 条异常，预览本身不会创建复核记录。

| 申请 | 金额（分） | 核验结果 |
| --- | ---: | --- |
| BX101 | 12,500 | 无异常 |
| BX102 | 8,000 | 缺少材料 |
| BX103 | 3,000 | 与 BX104 的凭证号重复 |
| BX104 | 4,500 | 原值 `" v03 "` 去空白并转大写后与 BX103 相同 |

在同一终端执行 `& $py -m scripts.demo submit --batch B001`。核对摘要后，60 秒内输入 `确认提交 B001`，直接回车可取消。同一员工再次确认同一批次时，只要材料快照和规则版本未变，就会返回已有复核编号。输入 `& $py -m scripts.demo status (Read-Host '复核编号')` 查询状态。

要让财务人员处理这笔申请，请在同一数据目录运行 `& $py -m scripts.demo init` 补齐模拟账户，再运行 `& $py -m scripts.demo serve`。按[演示指南](docs/demo.md)在本机完成授权、退回、修改和重新提交。

## 哪些操作交给模型

Agent 将不同问法映射到批次查询、异常核验或状态回查。MCP 让 nanobot 和终端通过同一套工具定义发现和调用服务。批次和动作已知时，直接用 `scripts.demo` 的固定流程即可。两条路径都由 Python 执行规则，让凭证规范化、查重和逐单证据可以复算。

```mermaid
flowchart LR
    Q["员工提问"] --> A["nanobot Agent<br/>可选模型"]
    A -->|只读工具| M["MCP · stdio"]
    C["员工命令行"] -->|预览或查状态| M
    C -->|核对材料并确认| W["短期 MCP 写进程"]
    M --> R["材料查询与规则核验"]
    W --> S["事务内重新核验材料与规则"]
    R --> D[("SQLite")]
    S --> D
    F["员工与财务"] -->|JWT| H["FastAPI<br/>材料版本与人工复核"]
    H --> D
```

无授权的 [MCP 服务](app/review_server.py)可发现四项工具，调用创建工具会得到 `UNCONFIRMED`。模型注册表只包含 `list_claims`、`check_claims` 和 `get_review_status`。聊天中宿主单独标明本轮没有执行提交或财务复核。模型可能误述业务事实，请以服务回执或状态查询为准。

[财务处理](app/workflow.py)将终态与处理意见一起提交。材料或规则已变化时，旧记录不能直接确认，仍可附理由退回。历史异常证据与当前材料分开展示。

## 验证与结果

```powershell
& $py -m pytest -q
& $py -m pytest -q tests/test_http_workflow.py::test_live_uvicorn_and_mcp
& $py -m evaluation.runner
& $py -m evaluation.runner --mode idempotency
```

| 验证范围 | 观测结果 |
| --- | --- |
| Windows · Python 3.12.3 · SQLite 3.45.1 | 128 项本地自动化测试通过，含本机 Uvicorn 与 MCP 子进程联动 |
| 离线业务 | 24/24，由程序选择动作，覆盖查询、异常、缺参、越权、确认与历史状态。该结果不衡量模型准确率 |
| 重复提交 | 业务组 15 轮共 150 次模拟提交，创建 15 条主记录，复用 135 次，额外重复 0 条。覆盖顺序、10 线程同授权和 10 线程不同授权 |
| 历史在线评测 | Agent 完整通过 10/12，两题回答无法按约定解析。配对的 8 题中，固定工具流程与历史 Agent 均为 8/8。另 8 组核验样本中，程序规则通过 8 组，无工具提示词通过 6 组 |

[实验设计与逐轮结果](docs/evaluation.md)区分本地离线回归与一次小样本历史在线运行。无保护对照组在简表中直接插入 150 行，其中 135 行为额外重复。两组校验路径不同，实验仅验证给定场景下的去重行为，不能推算生产重复率、并发容量、性能提升或单项措施的效果。

[Windows 离线工作流](.github/workflows/tests.yml)由 `push` 和 `pull_request` 触发。首次提交 `8e9768e` 的 `Offline tests` 在 GitHub Actions 上运行成功。上表中的测试数量来自本地回归，后续提交状态见 [Actions 运行记录](https://github.com/ContinueGoShopping/expense-review-agent/actions/workflows/tests.yml)。

## 工程边界

| 目录 | 职责 |
| --- | --- |
| [app/](app/) | MCP 服务、FastAPI、身份与范围校验、规则、事务、审计 |
| [scripts/](scripts/) | 终端、nanobot 接入、服务初始化、协议探测 |
| [evaluation/](evaluation/) | 合成样本、判分器、历史结果与实验入口 |
| [tests/](tests/) | 协议、权限、事务、并发、故障恢复与可移植性回归 |

项目使用 AI 辅助开发。依赖见[完整环境](requirements.txt)和[独立 API 环境](requirements-api.txt)。

本地 MCP 信任启动它的宿主，`--user` 用于切换模拟身份。`Grant` 是宿主传递的结构化授权数据，没有独立签名。独立写进程仅隔离工具能力，不提供操作系统沙箱。身份与文件访问仍依赖本机环境受控，详见[信任边界](docs/architecture.md)。

SQLite 适用于这里的单机演示。Docker 配置仅覆盖 API，尚未在 Linux 或真实容器中验证。可选在线问答会发送问题和工具结果，使用前请阅读[配置与数据边界](docs/deployment.md)。

## 上游项目与许可

- [HKUDS/nanobot](https://github.com/HKUDS/nanobot) 提供 Agent 循环、工具注册和模型适配。安装包为 [nanobot-ai 0.5.1](https://pypi.org/project/nanobot-ai/0.5.1/)，使用 [MIT 许可](https://github.com/HKUDS/nanobot/blob/main/LICENSE)。上游内含组件另见[第三方声明](https://github.com/HKUDS/nanobot/blob/main/THIRD_PARTY_NOTICES.md)。
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) 提供 FastMCP 和 stdio 客户端，[FastAPI](https://github.com/fastapi/fastapi) 提供 HTTP 框架。

本仓库通过依赖清单安装这些包。上游许可各自适用，分发依赖副本或镜像时需另行核对并保留适用的版权、许可和 NOTICE 声明。
