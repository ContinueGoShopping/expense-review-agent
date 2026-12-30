# 架构与数据一致性

[返回首页](../README.md) · [接口约定](api.md) · [并发验证](evaluation.md)

系统要解决两个不同的问题。员工确认后到真正写入前，材料可能已经变化。写入成功后，客户端也可能没收到响应。前者需要重新核验，后者需要识别已经完成的业务操作。

## 从预览到人工处理

```mermaid
sequenceDiagram
    actor E as 员工
    participant H as 本地宿主
    participant R as MCP 预览进程
    participant W as MCP 写进程
    participant D as SQLite
    participant A as FastAPI
    actor F as 财务
    E->>H: 核验 B001
    H->>R: check_claims
    R->>D: 按员工和批次读材料
    R-->>H: 原始材料、异常、快照摘要、规则版本
    H-->>E: 展示核验依据
    E->>H: 终端确认指定批次
    H->>H: 保存本地恢复编号与业务键
    H->>W: 带短期授权启动，调用 create_review
    W->>D: BEGIN IMMEDIATE，重新读取与核验
    alt 依据一致且仍有异常
        W->>D: 创建主记录与明细或读取已有记录
        W-->>H: CREATED 或 EXISTING
    else 依据变化
        W-->>H: 拒绝旧确认，要求重新预览
    end
    opt 写入后未收到结果
        H->>D: 按回执中的原业务键只读查询
    end
    opt 已取得待处理的复核编号
        F->>A: 登录后提交决定与预期版本
        A->>D: 复查权限和版本，确认时还要复查依据
        A->>D: 校验通过后原子写入终态与处理记录
    end
    E->>H: 按复核编号查询
    H->>R: get_review_status
    R->>D: 按本人和复核编号读取
    R-->>H: 当前状态及原始异常证据
    H-->>E: 展示结果
```

终端宿主在预览会话外单独启动写进程，成功后用原会话查回结果。模型问答可以参与预览，无法直接进入确认步骤。

## 两条身份路径

| 入口 | 谁提供身份 | 限制在哪里执行 |
| --- | --- | --- |
| 本地 MCP | [终端宿主](../scripts/review_host.py)启动子进程时绑定模拟员工和数据库 | [复核服务入口](../app/review_server.py)只接受批次或复核编号，数据访问按归属过滤 |
| 自然语言问答 | [Agent 宿主](../scripts/review_agent.py)沿用上述身份 | nanobot 注册表只开放三项读取工具，并核对实际注册集合。写入还需服务端校验授权 |
| HTTP | [认证模块](../app/auth.py)验证 JWT 后重新查询账户 | [工作流](../app/workflow.py)在读视图或写事务中检查启用状态、角色及财务授权范围 |

本机操作员能选择 `--user`，也能直接访问其有权限读取的本地文件。MCP 的信任前提是启动环境、宿主和文件系统受控。`Grant` 是进程间传递的短期确认数据，没有独立签名。HTTP 的登录、禁用和撤权机制只约束 HTTP 路径。本项目没有把 stdio 服务开放给不受信的远程用户。

## 核验规则和快照

[规则模块](../app/tools/claims.py)先按 `owner + batch_id` 取数，再把空值视为空字符串、去掉首尾空白、转大写。缺材料和凭证问题可以同时出现。空凭证不参加查重。非空凭证同批出现至少两次时，组内每张申请都记录一条疑似重复异常。

例如 U1 的 BX101 与 BX107 都用 V01，分属 B001、B002，不会相互触发。U2 的 B001 也有 V01，归属不同。U1 的 BX103、BX104 在同批命中同组，证据中保留关联单号。

[快照函数](../app/reviews.py)使用原始材料，按单号排序，对员工、批次和包含单号、金额、原始凭证、完整性标记、材料版本的列表做确定性 JSON 编码，再计算 SHA-256。即使改动后又恢复原值，版本仍已变化，旧确认会失效。规则版本是独立字段，规则变化也会使旧确认失效。

## 数据关系和写入约束

[数据库定义与迁移](../app/database.py)包含八张表。每次连接都启用外键，读写结束后关闭连接。

```mermaid
erDiagram
    users ||--o{ batches : owns
    batches ||--o{ claims : contains
    batches ||--o{ reviews : receives
    reviews ||--|{ review_issues : records
    reviews ||--o| review_actions : ends_with
    accounts ||--o{ review_actions : decides
    accounts ||--o{ finance_scope : assigned
    users ||--o{ finance_scope : covered
```

| 表 | 约束及含义 |
| --- | --- |
| `users`、`batches`、`claims` | 批次主键包含员工和批次号，申请按复合外键归属。金额用正整数分，材料版本从 1 开始 |
| `reviews` | `UNIQUE(owner, batch_id, snapshot_hash, rule_version)`，复核编号独立生成。状态决定复核版本 |
| `review_issues` | 每个复核、申请、异常类型最多一条。以独立 JSON 保存当时的证据，不外键引用可变的当前申请 |
| `accounts`、`finance_scope` | HTTP 账户持有角色和启用状态。员工账户名按模拟约定对应用户编号，二者没有直接外键。财务通过范围表关联员工 |
| `review_actions` | 以复核编号为主键，记录处理人、决定、意见和时间。一次终态转换至多对应一条处理记录 |

图示为正常业务关系。写入服务保证非空异常明细，读取时校验条数。数据库存有快照摘要与历史异常证据，不存每次提交时所有材料的完整副本。详情中的 `current_claims` 是当前值。

## 重复提交、材料变更与恢复

1. **确认。** 宿主等待交互输入最多 60 秒。匹配后生成另有 60 秒有效期的授权，绑定员工、批次、快照、规则版本和请求编号。发送前以排他创建方式写入只含业务键的回执，同一请求编号换业务键会被拒绝。
2. **提交。** [create_review](../app/reviews.py)先校验范围、时效和规则版本，进入 `BEGIN IMMEDIATE` 后重读材料并计算快照，重新核验异常与有效期。空批次、无异常或依据过期均不创建记录。
3. **去重。** 针对四列唯一键执行 `ON CONFLICT ... DO NOTHING RETURNING`。首次创建主表和明细，冲突时按原键读取已有编号、状态和证据。其他约束错误走异常路径。两个请求编号不同也可能指向同一条复核。
4. **重试。** 仅在进入业务写事务前遇到 `SQLITE_BUSY` 才做有限退避，最多尝试 5 次，等待预算约 1 秒。事务内错误回滚，提交结果不确定时优先查询，避免重复执行副作用。
5. **恢复。** `recover` 根据原用户、恢复编号和本地回执查询原业务键。即使当前材料改变，也无需用新快照猜测旧记录。回执本身不能授权写入。结果缺失或未知时请保留回执。

## 两种版本，两个并发问题

[材料编辑](../app/materials.py)使用申请自身的 `expected_version`。实际改变才升版，当前版本下提交相同值返回 `UNCHANGED`，旧版本即使提交相同值也会冲突。

| 复核状态 | 复核版本 | 可执行的后续操作 |
| --- | ---: | --- |
| `PENDING_REVIEW` | 1 | 授权财务在材料和规则均有效时完成复核，或填写原因退回 |
| `REVIEWED` | 2 | 终态，保留确认记录 |
| `RETURNED` | 2 | 终态，保留退回记录。材料实际变化且仍有异常时，可重新确认生成新记录 |

财务在写事务内复查账户、范围、待处理状态和版本。确认还要复查快照与规则。两名财务竞争时，先完成的决定与操作记录一起提交，后来者读到终态并收到冲突。若员工先改了材料，旧记录不能再确认，仍允许附理由退回。详见[并发测试](../tests/test_concurrency.py)与[跨协议测试](../tests/test_http_workflow.py)。

### 同一批次的多份待审记录

唯一约束包含材料快照。同一批次在待审期间修改材料，只要仍有异常，员工重新确认就会生成另一条待审记录。两条记录各有自己的复核编号，初始复核版本均为 1。新记录不会自动关闭旧记录。

例如，U1 提交 B001 后补齐 BX102 的材料，BX103 和 BX104 的重复凭证异常仍在。再次提交后，财务确认旧记录会得到 `409 MATERIAL_CHANGED`。财务可以完成新记录，再为旧记录填写理由并退回。旧详情的 `issues` 仍保留提交时的三条异常，`current_claims` 显示 BX102 已补齐，`materials_current` 为 `false`。该流程由 [test_pending_reviews_across_material_versions](../tests/test_http_workflow.py) 验证。

## 审计与局限

[文件审计](../app/audit.py)按字段白名单写入，使用文件锁并在约 2 MiB 时轮转，保留一份前代文件。[模型追踪](../app/telemetry.py)按调用 ID 对应请求和后续回填，再按工具、模拟身份、对象编号和唯一 trace 对照服务事件。缺失或歧义时保留未关联状态。

文件日志与数据库事务独立。HTTP 可通过 `X-Audit-Warning`、MCP 可通过 `audit_warning` 提示日志写入失败。处理历史以数据库为准。日志包含模拟对象标识，不具备防篡改或长期合规存档能力。
