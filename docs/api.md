# 接口约定

[返回首页](../README.md) · [流程演示](demo.md) · [架构与身份边界](architecture.md)

本地 HTTP 默认监听 `127.0.0.1:8000`。运行后可查看 [OpenAPI JSON](http://127.0.0.1:8000/openapi.json) 或 [Swagger UI](http://127.0.0.1:8000/docs)。MCP 使用本机 stdio，端口 8000 只提供 HTTP 服务。

## HTTP

[路由](../app/main.py)与[请求模型](../app/api_models.py)定义了以下业务接口。登录前请按[演示指南](demo.md)交互创建模拟账户。登录使用表单字段 `username`、`password`，返回 `access_token`、`token_type` 和 `expires_in`。业务请求使用 Bearer 认证。JWT 访问令牌有效期 900 秒，账户及授权范围在服务端复查。模拟密码使用 Argon2id 哈希存储。

| 方法 | 路径 | 身份和用途 |
| --- | --- | --- |
| GET | `/health` | 公开。检查能否访问账户表，正常返回 `{"status":"ok"}` |
| POST | `/api/v1/auth/login` | 公开。表单登录，响应禁止缓存 |
| GET | `/api/v1/auth/me` | 当前账户编号与角色 |
| GET | `/api/v1/batches` | 员工本人批次，含空批次 |
| GET | `/api/v1/claims` | 员工查本人材料。财务查范围内已有复核记录的批次材料 |
| GET | `/api/v1/claims/{claim_id}` | 与列表相同的可见范围 |
| PATCH | `/api/v1/claims/{claim_id}` | 仅员工改本人材料，传材料版本 |
| GET | `/api/v1/reviews` | 员工查本人复核，财务查授权范围内复核 |
| GET | `/api/v1/reviews/{review_id}` | 复核摘要、历史异常、当前材料、依据是否有效及处理意见 |
| POST | `/api/v1/reviews/{review_id}/approve` | 范围内财务确认，要求材料与规则仍有效 |
| POST | `/api/v1/reviews/{review_id}/return` | 范围内财务退回，必填理由，允许依据已变化 |

`claims` 与 `reviews` 列表均返回数组，支持 `batch_id`、`limit`（默认 20，1～100）、`offset`（默认 0，0～1,000,000）。复核列表还支持 `status`，按创建时间和复核编号降序。例如 `GET /api/v1/reviews?batch_id=B001&status=PENDING_REVIEW&limit=10`。

### 写入示例

员工在 `PATCH /api/v1/claims/BX105` 上传以下 JSON。`expected_version` 取自这张申请。允许修改 `amount_cents`（正整数分）、`voucher`（最多 128 字符，允许 null）、`materials_complete`（布尔值），至少提供一项。未知字段会被拒绝。

```json
{
  "expected_version": 1,
  "voucher": "V05",
  "materials_complete": true
}
```

全新样例的成功响应为 `{"code":"UPDATED","version":2}`。未改变内容时返回 `UNCHANGED` 和原版本。请先读取最新版本再决定是否修改。

财务在确认或退回接口上传复核版本。以下是退回请求，`comment` 去首尾空白后限 1～500 字符。确认时可省略意见。

```json
{
  "expected_version": 1,
  "comment": "请补充凭证编号"
}
```

成功返回复核详情。`issues` 描述提交时的异常，`current_claims` 反映当前材料，`materials_current` 与 `rules_current` 分别检查材料和规则是否仍匹配。原记录已到终态时再次处理返回 409。HTTP 没有创建复核的 POST 接口。

### 失败处理

响应包含 `code` 和 `message`。保留响应头 `X-Request-ID` 便于定位。`X-Audit-Warning: unavailable` 表示文件审计异常，请先核对业务结果。

| HTTP | 示例代码 | 推荐动作 |
| ---: | --- | --- |
| 401 | `INVALID_LOGIN`、`INVALID_TOKEN` | 检查账户是否启用，重新登录 |
| 403 | `FORBIDDEN` | 核对当前身份与角色 |
| 404 | `NOT_FOUND` | 当前可见范围无该对象，不推断其他员工数据 |
| 409 | `VERSION_CONFLICT`、`ALREADY_PROCESSED` | 重新读取详情，保留先完成的操作 |
| 409 | `MATERIAL_CHANGED`、`RULE_CHANGED` | 停止确认旧依据，必要时填写原因退回 |
| 422 | `INVALID_ARGUMENT`、`INVALID_DECISION` | 核对编号、类型、必填字段与长度 |
| 503 | `DB_BUSY`、`DB_UNAVAILABLE`、`UNKNOWN` | 先核对持久化状态，尤其在结果未知时避免盲目重发 |
| 500 | `INTERNAL_ERROR` | 记录请求编号并检查本机服务 |

## MCP

[复核服务](../app/review_server.py)由[本地宿主](../scripts/review_host.py)启动。每项工具只接收一个字段，禁止附带身份、角色、授权或其他参数。批次号为 `B` 加三位 ASCII 数字，复核编号为 `R` 加 32 位小写十六进制。工具成功执行时从 `structuredContent` 读取业务结果，协议调用成功也可能得到业务拒绝。

| 工具 | 输入示例或字段 | 主要输出 |
| --- | --- | --- |
| `list_claims` | `{"batch_id":"B001"}` | `found`、`claims`，凭证已规范化，金额以分计 |
| `check_claims` | `{"batch_id":"B001"}` | 命中时含 `checked`、`issues`、`issue_count`、原始材料、`snapshot_hash` 和 `rule_version` |
| `get_review_status` | `review_id` | 当前用户可见的状态、时间与历史证据，结果码 `FOUND` 或 `NOT_FOUND` |
| `create_review` | `{"batch_id":"B001"}` | 仅带有效授权的进程可写，`CREATED` 或 `EXISTING` 返回同一业务键对应的编号 |

**发现列表与写权限分开检查。** 无授权的复核进程可以发现四项工具，直接调用写工具得到 `UNCONFIRMED`。nanobot 宿主只注册前三项，工具名前缀为 `mcp_expense_`。用户确认后，独立写进程仅暴露 `create_review`。伪造参数会触发协议级错误。业务范围错误、过期、材料变化和规则变化分别返回 `SCOPE_MISMATCH`、`EXPIRED`、`MATERIAL_CHANGED`、`RULE_CHANGED`。

| 编号 | 用途 |
| --- | --- |
| `review_id` | 复核记录主键，供 HTTP 和 MCP 查询 |
| 本地恢复编号 | 终端生成的 `request_id`，按原用户和回执查询原业务键 |
| `X-Request-ID` | HTTP 服务为本次请求生成的标识 |
| `tool_call_id` 与 `trace` | 分别关联模型请求与回填、工具结果与服务端事件 |

另有两个独立的协议演示入口。[单号服务](../app/mcp_server.py)提供 `get_claim_status(claim_id)`，使用固定模拟数据。[批次服务](../app/batch_server.py)只提供列表与核验，不生成复核确认依据。两者可分别用 `python -m scripts.mcp_probe` 及 `python -m app.database` 后的 `python -m scripts.batch_agent` 验证。
