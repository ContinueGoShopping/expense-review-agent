# Expense Review Agent · 基于 MCP 的企业智能报销预审与复核系统

员工可以问「B001 哪几张单据需要补材料？」，也可以直接用命令核验。模型通过只读工具查询事实，Python 规则给出逐单证据。员工在本地终端确认后，系统才创建复核记录。财务人员通过 HTTP 接口确认或退回，员工可回查处理结果。

本项目用合成数据演示企业报销流程。`REVIEWED` 仅表示模拟人工复核完成，不涉及付款或真实财务审批。**无需模型密钥即可运行预审、提交、复核和测试。**

[完整演示](docs/demo.md) · [架构与数据一致性](docs/architecture.md) · [HTTP 与 MCP 接口](docs/api.md) · [测试与实验](docs/evaluation.md) · [运行与部署](docs/deployment.md)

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

- **限制模型权限。** [Agent 宿主](scripts/review_agent.py)只注册查询批次、核验和查询状态三项工具。写进程由[终端宿主](scripts/review_host.py)单独启动，工具参数不能指定用户或授权。
- **把确认绑定到材料。** [复核服务](app/reviews.py)在写事务内重新读取材料。金额、凭证或版本变化会使旧确认失效。相同员工、批次、快照和规则版本只保留一条复核记录。
- **保留历史依据。** [财务处理](app/workflow.py)把终态与处理意见一起提交。依据过期时允许附理由退回。原异常明细保留，修改材料后可重新核验。
- **区分请求与结果。** 提交响应丢失时，可按发送前保存的本地恢复编号只读查询。HTTP 请求编号和 MCP 追踪标识用于排查，业务结果以数据库为准。

## 验证与结果

```powershell
& $py -m pytest -q
& $py -m pytest -q tests/test_http_workflow.py::test_live_uvicorn_and_mcp
& $py -m evaluation.runner
& $py -m evaluation.runner --mode idempotency
```

| 验证范围 | 观测结果 |
| --- | --- |
| Windows · Python 3.12.3 · SQLite 3.45.1 | 125 项自动化测试通过，含本机 Uvicorn 与 MCP 子进程联动 |
| 离线业务 | 24/24，覆盖查询、异常、缺参、越权、确认与历史状态 |
| 重复提交 | 简化无保护表与业务服务各 150 次调用，分别多出 135 行和 0 行。每组含顺序和 10 线程场景 |
| 历史在线评测 | Agent 完整通过 10/12，两题回答无法按约定解析。相同 8 组核验样本中，程序规则通过 8 组，无工具提示词通过 6 组 |

[实验设计、逐轮计数和脱敏结果](docs/evaluation.md)说明各项分母、模型请求数与对照限制。线上结果来自一次小样本历史运行，当前离线回归未调用模型。简表对照用于展示重复写入风险，不能推算生产吞吐量或故障率。

[GitHub Actions](.github/workflows/tests.yml) 已配置在 push 与 pull request 时运行 Windows 离线测试。上表是本机实测结果，工作流尚未在 GitHub 上运行。

## 工程边界

| 目录 | 职责 |
| --- | --- |
| [app/](app/) | MCP 服务、FastAPI、身份与范围校验、规则、事务、审计 |
| [scripts/](scripts/) | 终端、nanobot 接入、服务初始化、协议探测 |
| [evaluation/](evaluation/) | 合成样本、判分器、历史结果与实验入口 |
| [tests/](tests/) | 协议、权限、事务、并发、故障恢复与可移植性回归 |

项目使用 AI 辅助开发。项目自建报销数据模型、核验规则、MCP 服务与宿主权限控制、确认与恢复流程、财务处理和评测。依赖见[完整环境](requirements.txt)和[独立 API 环境](requirements-api.txt)。

本地 MCP 信任启动它的宿主，`--user` 用于切换模拟身份。SQLite 适用于这里的单机演示。Docker 配置仅覆盖 API，尚未在 Linux 或真实容器中验证。可选在线问答会发送问题和工具结果，使用前请阅读[配置与数据边界](docs/deployment.md)。

## 上游项目与许可

- [HKUDS/nanobot](https://github.com/HKUDS/nanobot) 提供 Agent 循环、工具注册和模型适配。安装包为 [nanobot-ai 0.5.1](https://pypi.org/project/nanobot-ai/0.5.1/)，使用 [MIT 许可](https://github.com/HKUDS/nanobot/blob/main/LICENSE)。上游内含组件另见[第三方声明](https://github.com/HKUDS/nanobot/blob/main/THIRD_PARTY_NOTICES.md)。
- [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) 提供 FastMCP 和 stdio 客户端，[FastAPI](https://github.com/fastapi/fastapi) 提供 HTTP 框架。

本仓库通过依赖清单安装这些包。上游许可各自适用，分发依赖副本或镜像时需另行核对并保留适用的版权、许可和 NOTICE 声明。
