# 演示一次报销复核

[返回首页](../README.md) · [接口约定](api.md) · [运行排错](deployment.md)

本次演示验证三个结果。员工重复确认只生成一条复核记录，员工无法给自己做财务确认，财务处理后能从 MCP 读到相同状态。全程使用模拟账户和本地数据，无需模型密钥。

本机已通过文末的自动化测试验证协议交互。以下手动输入、Swagger 点击和独立 SQL 示例供复现，尚未逐项人工操作。

## 1. 准备共享数据目录

按 [README](../README.md) 安装依赖，在项目根目录开两个 PowerShell 窗口。终端 A 可以接着使用首页创建的演示目录。若已有环境变量指向其他库，请在新窗口指定全新目录。

```powershell
$env:PYTHONUTF8 = '1'
$py = '.\.venv\Scripts\python.exe'
if (-not $env:EXPENSE_DATA_DIR) {
    $env:EXPENSE_DATA_DIR = Join-Path (Get-Location).Path ('.runtime\demo-' + [guid]::NewGuid().ToString('N'))
}
Write-Output $env:EXPENSE_DATA_DIR
& $py -m scripts.demo init
& $py -m scripts.demo serve
```

在提示中为 U1、U2、F1、F2 分别设置 12～128 位临时模拟密码。`init` 只补缺失账户，已有密码和权限保留。F1 的初始范围是 U1，F2 的初始范围是 U2。

打开[健康检查](http://127.0.0.1:8000/health)，预期得到 `{"status":"ok"}`。进入 [Swagger UI](http://127.0.0.1:8000/docs)，点 **Authorize**，输入 U1 和对应密码，客户端字段留空。用 `GET /api/v1/auth/me` 确认角色为 `EMPLOYEE`。Swagger 页面可能需要网络加载静态资源，无外网时可直接运行文末的协议测试。

## 2. 在终端 B 预览并提交

粘贴终端 A 打印的目录，两个进程都要在启动前拿到同一路径。

```powershell
$env:PYTHONUTF8 = '1'
$py = '.\.venv\Scripts\python.exe'
$env:EXPENSE_DATA_DIR = Read-Host '粘贴终端 A 的完整数据目录，不加引号'
& $py -m scripts.demo list --user U1 --batch B001
& $py -m scripts.demo check --user U1 --batch B001
& $py -m scripts.demo list --user U1 --batch B900
```

B001 有四张申请。BX102 缺材料，BX103 和 BX104 的规范化凭证号均为 V03。B900 属于 U2，U1 得到 `found=false`。此时未发生提交。

```powershell
& $py -m scripts.demo submit --user U1 --batch B001
& $py -m scripts.demo submit --user U1 --batch B001
$rid = Read-Host '粘贴 R 开头的完整复核编号'
& $py -m scripts.demo status $rid --user U1
```

每次核对摘要，在交互终端中于 60 秒内准确输入 `确认提交 B001`。空输入、超时和管道输入均取消。新库首次返回 `CREATED`，再次返回 `EXISTING`，两次的 `review_id` 相同。若沿用已提交的库，两次都可能为 `EXISTING`。

**响应中断时请找回恢复编号。** 发送前打印的 32 位恢复编号标记一次确认，与 `R` 开头的复核编号用途不同。使用原用户和原目录执行以下只读命令。`UNKNOWN` 表示结果仍不确定，请稍后再查。

```powershell
& $py -m scripts.demo recover (Read-Host '粘贴本地恢复编号') --user U1
```

## 3. 处理并核对结果

在 Swagger 中将 `{review_id}` 替换为刚才的编号。切换角色前先在 **Authorize** 中退出原账户。

| 身份 | 操作 | 预期 |
| --- | --- | --- |
| U1 | `GET /api/v1/reviews/{review_id}` | `PENDING_REVIEW`，版本 1，含三条历史异常 |
| U1 | `POST /api/v1/reviews/{review_id}/approve`，请求体 `{"expected_version":1}` | 403，状态不变 |
| F1 | 调用同一接口，提交 `{"expected_version":1,"comment":"已核对模拟材料"}` | `REVIEWED`，版本 2 |
| F1 | 再次提交同一请求 | 409，`ALREADY_PROCESSED`，保留第一次意见 |
| U1 | 重新读取详情 | 可见处理人、意见和时间 |

在终端 B 对比 MCP 与独立 SQL。新库仅完成以上操作时，应返回一条 `REVIEWED`、版本 2、三条异常、一次财务操作。

```powershell
& $py -m scripts.demo status $rid
@"
from app.database import SERVICE_DB, connection
with connection(SERVICE_DB) as db:
    print(db.execute("""
        SELECT status, version, issue_count,
               (SELECT count(*) FROM review_actions a WHERE a.review_id = r.review_id)
        FROM reviews r WHERE owner = 'U1' AND batch_id = 'B001'
    """).fetchall())
"@ | & $py -
```

## 4. 用另一个批次演示退回与重提

1. 终端 B 运行 `& $py -m scripts.demo submit --batch B002`，输入 `确认提交 B002`。记录新编号。BX105 缺材料且凭证为空，BX106 凭证也为空。
2. F1 在 `POST /api/v1/reviews/{review_id}/return` 发送 `{"expected_version":1,"comment":"请补凭证"}`，确认状态为 `RETURNED`。
3. U1 在 `PATCH /api/v1/claims/BX105` 发送 `{"expected_version":1,"materials_complete":true,"voucher":"V05"}`。材料版本升为 2，重发旧版本应返回 409。
4. 再次提交 B002。BX106 仍有异常，复核编号会变化。原详情保留旧证据且 `materials_current=false`。若所有异常都已消除，预览会提示无需复核。

演示结束后在终端 A 按 Ctrl+C。数据、签名密钥和本地回执保存在演示目录，请勿分享该目录。

## 自动验证同一流程

```powershell
& $py -m pytest -q tests/test_http_workflow.py::test_live_uvicorn_and_mcp
& $py -m pytest -q tests/test_portability.py::test_demo_confirm_recover_status
```

测试使用临时库、合成账户和模拟确认输入。第一项启动真实本机 Uvicorn 与 MCP 子进程，另外覆盖响应丢失、材料变化后拒绝确认及独立 SQL 核对。第二项检查重复提交、状态和恢复编号的用户隔离。可选的[自然语言问答](deployment.md)独立于以上流程。
