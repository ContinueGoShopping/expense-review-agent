# 测试、实验设计与结果复核

[返回首页](../README.md) · [合成样本](../evaluation/cases.py) · [执行器](../evaluation/runner.py) · [指标实现](../evaluation/metrics.py)

这里区分自动化测试、离线业务评测和历史在线实验。一次 pytest 用例可能发起多次请求，一道模型题也可能经过多轮推理。各项分母不可相加。

## 如何复现

在项目根目录使用[完整环境](deployment.md)。下面的命令均无需模型密钥。`--summary` 只读取结果文件并按当前指标代码汇总。

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -m pytest -q
& $py -m evaluation.runner
& $py -m evaluation.runner --mode fixed
& $py -m evaluation.runner --mode rules
& $py -m evaluation.runner --mode idempotency
& $py -m evaluation.runner --summary evaluation/results/idempotency.json
& $py -m evaluation.runner --summary evaluation/results/online.json
```

每次新评测在 `.runtime/evaluation/<run_id>/results.json` 保存结果。首行打印运行目录。可用 `--case W03` 单独检查重复提交。幂等模式固定执行全套场景。出现失败、待判定、错误或阻塞时，常规运行返回非零退出码。

| 当前离线验证 | 规模与结果 | 验证内容 |
| --- | --- | --- |
| pytest | 128/128 | 规则、协议、权限、并发、回滚、恢复、配置、入口与脱敏结果复算 |
| [offline](../evaluation/results/offline.json) | 24/24 | 4 项查询、5 项异常、3 项输入歧义、4 项权限、4 项确认、4 项历史状态 |
| [fixed](../evaluation/results/fixed.json) | 8/8 | 已知意图与参数，通过 nanobot 注册表执行真实 MCP 工具 |
| [rules](../evaluation/results/rules.json) | 8/8 | Python 规则与独立标准答案比对 |
| [idempotency](../evaluation/results/idempotency.json) | 30/30 轮 | 两组各 150 次服务层或模拟表写入请求 |

表中链接是脱敏后的历史样本，供逐行对照。离线重跑使用独立临时数据库，每种模式的模型请求数均为 0。离线业务由程序选择动作，多数经 stdio 调用，财务退回直接调用工作流，未注册的越权工具在分发前拒绝。7 项边界探测为 P01～P04、W01、W04、S01，均包含在 24 项之内。缺参等场景验证程序处理逻辑，无法据此评价模型理解能力。

## 重复提交实验

### 先定义一次重复

目标是检验同一业务对象被反复提交时，最终留下多少条主记录。固定使用 U1 的 B001，4 张申请、3 条异常。每个实验轮次从一个全新 SQLite 文件开始，只涉及一个业务键。

```text
业务键 = (owner, batch_id, snapshot_hash, rule_version)
该轮额外重复行数 = 主表总行数 − 按上述四列分组的组数
实验组额外重复行数 = 各轮额外重复行数之和
```

`request_id` 标记一次确认，不参与业务键。数据中的 `unique` 是各库分组数之和。15 个独立库各有 1 组，即使材料完全相同也分别计数。这里的“重复”指多写的复核主记录，与规则识别出的重复凭证是两个指标。

### 两组做了什么

- **无保护模拟组**在独立的 `baseline` 简表上执行普通 INSERT。表包含业务键四列和请求编号，没有业务唯一约束或冲突复用逻辑。它沿用相同的 SQLite 写事务封装，但不执行完整复核校验，也不生成异常明细。
- **业务组**直接调用 [reviews.create_review](../app/reviews.py)。服务重新核验、写入带四列唯一约束的 `reviews`，冲突时读取同一记录。每轮还检查结果编号一致、按业务键恢复成功、异常明细恰为 3 条及外键完整性。

[trial 与 idempotency](../evaluation/offline.py)对每种场景执行 5 轮，每轮每组 10 次。顺序组复用同一份授权。两种并发场景使用 `ThreadPoolExecutor(max_workers=10)` 和 10 方屏障，分别复用同一授权或生成 10 份独立授权。SQLite 仍串行处理写事务。两组依次运行，共 30 个独立库、300 次提交尝试。生成授权、读取结果及恢复查询不计入提交次数。

| 场景 | 每轮请求编号数 | 每组请求 | 简表记录 / 额外行 | 业务主记录 / 额外行 |
| --- | ---: | ---: | ---: | ---: |
| 顺序，单线程 | 1 | 5 × 10 | 50 / 45 | 5 / 0 |
| 10 线程，同编号 | 1 | 5 × 10 | 50 / 45 | 5 / 0 |
| 10 线程，不同编号 | 10 | 5 × 10 | 50 / 45 | 5 / 0 |
| 合计 | — | 150 | 150 / 135 | 15 / 0 |

业务组 15 轮共 150 次提交全部成功。每轮 1 次 `CREATED`、9 次 `EXISTING`，总计创建 15 条主记录、复用 135 次，留下 45 条明细。额外重复主记录为 **15 × (1 − 1) = 0**。复用已有记录也算请求成功。

模拟组每轮 10 次普通插入全部成功，共写入 150 行。每轮只有一个业务键，因此额外重复行数由对照构造决定，为 **15 × (10 − 1) = 135**。

可直接从[逐轮 JSON](../evaluation/results/idempotency.json)复算，不依赖预先汇总的数字。

```powershell
$rows = (Get-Content -Raw -Encoding UTF8 evaluation/results/idempotency.json | ConvertFrom-Json).rows
$rows | Group-Object protected,scenario | ForEach-Object {
    $g = $_.Group
    $records = ($g | Measure-Object records -Sum).Sum
    $keys = ($g | Measure-Object unique -Sum).Sum
    [pscustomobject]@{
        Group = $_.Name
        Rounds = $_.Count
        Requests = ($g | Measure-Object requests -Sum).Sum
        Records = $records
        Duplicates = $records - $keys
        Errors = ($g | Measure-Object errors -Sum).Sum
    }
}
```

**解释范围。** 模拟组是刻意构造的无保护反例。两组表结构和校验路径不同，不能把差值归因于单一代码改动。顺序组本身贡献了 45 条额外行。这里只验证固定负载下的业务去重，没有测量线上故障率、HTTP 吞吐、分布式一致性或 150 路并发。

## 历史在线实验

[online.json](../evaluation/results/online.json)记录一次 20 题的运行，模型为 `glm-4.5-flash`，提示版本 `expense-eval-v1`。记录配置为 temperature 0.1、max_tokens 768、关闭思考，Agent 最多 3 轮，整次预算 50 次。实际记录 **30 次模型请求**，全部 HTTP 200。接口成功仍可能回答错误。当前验证仅重算归档数据，未重新发送模型请求。

| 模式 | 题目与通过数 | 模型请求 | 工具调用 | 供应商报告的总 token |
| --- | --- | ---: | ---: | ---: |
| Agent 全集 | 10/12 | 22 | 10 | 17,970 |
| 其中与 fixed 配对的子集 | 8/8 | 16 | 8 | 13,465 |
| 无工具提示词 | 6/8 | 8 | 0 | 1,518 |
| 在线合计（两种任务分开判分） | 12 + 8 题 | 30 | 10 | 19,488 |

配对子集已经包含在 Agent 全集中。在线计量按 [HTTPX 请求钩子](../app/telemetry.py)记录出站模型请求，区别于题数、工具调用次数和数据库写入次数。幂等实验的 `rows[].requests` 是业务请求数量，顶层 `api_requests` 才是模型请求数。

### 模型选工具与固定流程

- 12 题包括 Q01～Q04、E01～E04、M01、P01、P03、S04。10 道需工具题都选对了工具和参数。两道无需工具题 M01 和 P03 均未调用工具，但最终回答无法解析，标为 `REVIEW`，不计通过。故工具选择为 10/10，免工具选择为 2/2，免工具完整通过为 0/2。
- Q01～Q04 和 E01～E04 组成 8 道配对题。固定流程预先取得工具与参数，Agent 从自然语言选择。两边各通过 8/8、各调用工具 8 次。固定流程无需模型，Agent 在该子集使用 16 次模型请求。
- [判分逻辑](../evaluation/online.py)核对数据库状态、工具序列、参数、调用关联、结果码和结构化事实。仅有自然语言回复或 HTTP 200 都不足以判定通过。历史文件保存结构化记录，无法用它完整重放原始模型交互或重新验证全部回填细节。

### 程序规则与无工具提示词

T01～T08 使用相同的合成材料、作用域和标准答案。程序直接运行规则，无工具模型读取材料与文字规则后输出异常对。每道题的异常集合必须完全匹配。明细指标按题内 `(claim_id, issue_type)` 比对后跨题累加。

| 方法 | 整题通过 | TP / FP / FN | 精确率 | 召回率 | F1 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 程序规则 | 8/8 | 11 / 0 / 0 | 11/11 | 11/11 | 1.00 |
| 无工具提示词 | 6/8 | 8 / 1 / 3 | 8/9 | 8/11 | 0.80 |

T06 的三张同号凭证均被漏报，T08 多报一条缺材料。精确率为 TP/(TP+FP)，召回率为 TP/(TP+FN)，F1 为 2TP/(2TP+FP+FN)。无法解析的输出另计 `unscorable`，按空预测集合比较。样本规模很小，不足以证明其他模型、业务分布或提示版本下的普遍差异。

### 统计口径和可追溯性

- `success` 以全部计划题为分母。`valid_success` 的分母包括 `PASS`、`FAIL` 和 `REVIEW`，排除 `ERROR` 与 `BLOCKED`。空分母及未完整返回的 token 用量记为 `null`。
- 耗时按有 `duration_ms` 的行计算，P95 是升序第 `ceil(0.95 × n)` 项。固定流程与 Agent 在工具注册后开始计时，规则只计核验调用，无工具提示词包含网络等待。小样本 P95 往往等于最大值，不做端到端提速比较。
- [脱敏结果](../evaluation/results/)保留题目编号、判分与实验轮次，移除逐请求日志、服务事件和运行标识。在线题目用 `model_calls` 和 `tokens` 保存每题用量，文件中的 `http_status_counts` 是全程状态码计数。`--summary` 可从题级或轮次数据复算指标，无法还原原始请求。
- 历史在线源码摘要以 `b8e8b3cf` 开头，四组离线摘要以 `f362b9e8` 开头，完整值见各文件的 `revision.source_sha256`。它们标识不同工作区快照。比较基于匹配的题目和标准答案，无法声称同一源码或同一时刻的严格对照。
- 当前执行器对 `app/`、`scripts/`、`evaluation/` 的 Python 路径与规范化换行后的内容计算摘要，不覆盖依赖或运行环境。无 Git 元数据时新结果的 `revision.base` 留空。

## 单独检查并发与真实协议

[离线 Agent 测试](../tests/test_portability.py)用本地模拟 Provider 驱动真实 nanobot AgentRunner 和 MCP stdio，核对工具集合、两轮回填、调用关联和只读提示。模拟回答用于验证宿主行为，不计入历史在线评测。

```powershell
& $py -m pytest -q tests/test_concurrency.py::TestCompetition tests/test_http_workflow.py::test_competition
& $py -m pytest -q tests/test_http_workflow.py::test_live_uvicorn_and_mcp
```

[并发套件](../tests/test_concurrency.py)还覆盖两个进程竞争、不同员工和批次、版本冲突及提交与编辑竞争。[HTTP 套件](../tests/test_http_workflow.py)使用测试客户端检查两方竞争，另用真实本机服务、stdio 及独立 SQL 检查全流程。这些测试不计入上面的 300 次实验请求。需要自行重新采样在线结果时，请先了解[数据发送和预算](deployment.md)。
