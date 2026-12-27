"""默认离线只读。--submit 要求真实终端，--online 仅使用临时演示库。"""
import argparse
import asyncio
import json
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter, time
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from app import audit, reviews
from app.database import DB, connection, initialize
from app.tools.claims import validate_batch

DEMO = DB.parent / "day03" / "claims.sqlite3"
READ = {"list_claims", "check_claims", "get_review_status"}


def environment(path, owner, grant=None):
    env = {"EXPENSE_DB": str(path.resolve()), "EXPENSE_USER": owner}
    if grant is not None:
        env["EXPENSE_GRANT"] = grant.model_dump_json()
    return env


@asynccontextmanager
async def session(path, owner, grant=None):
    params = StdioServerParameters(command=sys.executable, args=["-m", "app.review_server"],
                                   env=environment(path, owner, grant))
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        async with asyncio.timeout(35):
            await client.initialize()
            tools = (await client.list_tools()).tools
        expected = {"create_review"} if grant else READ | {"create_review"}
        if {t.name for t in tools} != expected:
            raise RuntimeError("工具范围异常")
        print("stdio", sorted(expected))
        yield client


async def call(client, tool, **args):
    reply = await asyncio.wait_for(client.call_tool(tool, args), 15)
    if reply.isError or not reply.structuredContent:
        raise RuntimeError("MCP 调用失败")
    data = reply.structuredContent
    print(tool, json.dumps(data, ensure_ascii=False, indent=2))
    return data


def terminal(prompt):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return ""
    answers = Queue()

    def read():
        try:
            answers.put(input(prompt))
        except (EOFError, OSError):
            answers.put("")

    Thread(target=read, daemon=True).start()
    try:
        return answers.get(timeout=60)
    except Empty:
        return ""


def confirm(owner, report, ask):
    batch = report["batch_id"]
    phrase = f"确认提交 {batch}"
    try:
        answer = ask(f"{owner}，60 秒内准确输入「{phrase}」提交人工复核，其他输入取消：")
    except (EOFError, TimeoutError, KeyboardInterrupt):
        return None
    if answer != phrase:
        return None
    return reviews.Grant(owner=owner, batch_id=batch, snapshot_hash=report["snapshot_hash"],
                         rule_version=report["rule_version"], expires_at=time() + 60,
                         request_id=uuid4().hex)


def counts(path, owner=None):
    with connection(path) as db:
        if owner is not None:
            return db.execute("""
                SELECT count(DISTINCT r.review_id),count(i.claim_id)
                FROM reviews r LEFT JOIN review_issues i ON i.review_id=r.review_id
                WHERE r.owner=?
            """, (owner,)).fetchone()
        return db.execute("SELECT (SELECT count(*) FROM reviews),count(*) FROM review_issues").fetchone()


def receipt_path(path, owner, request_id):
    if owner not in ("U1", "U2") or not re.fullmatch("[0-9a-f]{32}", request_id):
        raise ValueError("恢复编号或用户格式错误")
    return path.parent / (path.name + ".receipts") / owner / (request_id + ".json")


def recover(path, owner, request_id):
    start = perf_counter()
    try:
        receipt = receipt_path(path, owner, request_id)
        key = reviews.ReviewKey.model_validate_json(receipt.read_bytes())
    except FileNotFoundError:
        return reviews.result("NOT_FOUND")
    except (ValueError, OSError):
        return reviews.result("UNKNOWN")
    result = reviews.recover_review(path, owner, key)
    if not audit.emit(path.parent, "recovery", actor_id=owner, entrypoint="host", request_id=request_id,
                      review_id=result.get("review_id"), code=result["code"], duration_ms=audit.elapsed(start)):
        result["audit_warning"] = True
    return result


async def submit_confirmed(path, owner, grant):
    if not isinstance(grant, reviews.Grant):
        return reviews.result("UNCONFIRMED")
    if owner != grant.owner:
        return reviews.result("SCOPE_MISMATCH")
    # 发送前持久化原始业务键。无有效期或授权信息，不能用作 Grant。
    receipt = receipt_path(path, owner, grant.request_id)
    key = reviews.ReviewKey(**grant.model_dump(include=set(reviews.ReviewKey.model_fields)))
    try:
        receipt.parent.mkdir(parents=True, exist_ok=True)
        try:
            with receipt.open("x", encoding="utf8") as file:
                file.write(key.model_dump_json())
        except FileExistsError:
            if reviews.ReviewKey.model_validate_json(receipt.read_bytes()) != key:
                return reviews.result("SCOPE_MISMATCH")
    except (OSError, ValueError):
        return reviews.result("NOT_SENT")
    print("本地恢复编号", grant.request_id, flush=True)
    dispatched = False
    try:
        async with session(path, owner, grant) as writer:
            dispatched = True
            reply = await call(writer, "create_review", batch_id=grant.batch_id)
    except Exception:
        # 包含 stdio 会话关闭时的 ExceptionGroup。未收到回包不代表写入失败。
        if not dispatched:
            return reviews.result("NOT_SENT")
        reply = reviews.result("UNKNOWN")
    if reply["code"] != "UNKNOWN":
        return reply
    audit.emit(path.parent, "response_missing", actor_id=owner, entrypoint="host",
               request_id=grant.request_id, code="UNKNOWN")
    restored = recover(path, owner, grant.request_id)
    if restored["ok"]:
        print("从已提交记录恢复", restored["review_id"])
        return restored
    print("提交结果未知，请稍后使用 --recover 查询")
    return reply


async def demo(path, owner="U1", batch="B001", ask=None, review_id=None):
    before = counts(path, owner)
    async with session(path, owner) as reader:
        if review_id:
            return await call(reader, "get_review_status", review_id=review_id)
        print("当前用户", owner, "金额单位为分")
        report = await call(reader, "check_claims", batch_id=batch)
        if not report.get("found"):
            print(report.get("message", "当前用户未找到批次"))
            return report
        if not report["issues"]:
            print("无需人工复核" if report["checked"] else "空批次")
            return report
        print(f"{owner} / {batch}，核验 {report['checked']} 张，发现 {report['issue_count']} 条异常")
        for issue in report["issues"]:
            print(json.dumps(issue["claim_id"], ensure_ascii=False), issue["reason"])
        if ask is None:
            print("只读预览，未提交")
            return report
        grant = confirm(owner, report, ask)
        if grant is None:
            print("已取消，本人主表和明细行数", before, "→", counts(path, owner))
            return None
        created = await submit_confirmed(path, owner, grant)
        if created["ok"]:
            return await call(reader, "get_review_status", review_id=created["review_id"])
        print(created["message"])
        return created


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", choices=["U1", "U2"], default="U1")
    parser.add_argument("--batch", default="B001")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--submit", action="store_true", help="终端确认后提交")
    mode.add_argument("--status", help="复核编号")
    mode.add_argument("--recover", help="用本地恢复编号只读查询原始业务结果")
    mode.add_argument("--online", action="store_true", help="智谱五题测试，临时库内模拟确认")
    args = parser.parse_args()
    if args.recover is not None:
        print(json.dumps(recover(DEMO, args.user, args.recover), ensure_ascii=False, indent=2))
        return
    if args.online:
        if args.user != "U1" or args.batch != "B001":
            parser.error("在线验收使用固定场景")
        from scripts.review_agent import run
        with TemporaryDirectory() as folder:
            path = Path(folder) / "online.sqlite3"
            initialize(path)
            asyncio.run(run(path))
        return
    try:
        validate_batch(args.batch)
        if args.status is not None:
            reviews.validate_review(args.status)
    except ValueError:
        parser.error("批次或复核编号格式错误")
    initialize(DEMO)
    asyncio.run(demo(DEMO, args.user, args.batch, terminal if args.submit else None, args.status))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit("已中断，如已提交请核对复核状态") from None
    except Exception as error:
        raise SystemExit(type(error).__name__) from None
