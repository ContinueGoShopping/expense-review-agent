"""程序评测和临时对照表。不会调用模型。"""
import asyncio
import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from app import audit, database, materials, reviews, workflow
from app.auth import Actor
from app.tools import claims
from evaluation.cases import LIST, STATUS, CHECK, answer
from evaluation.shared import authorize, facts, server_events, state
from scripts import review_host


def rules(path, sample, row):
    with database.connection(path,"rwc") as db:
        db.executescript(database.SCHEMA)
        db.executemany("INSERT INTO users VALUES (?,?)",[("U1","甲"),("U2","乙")])
        db.executemany("INSERT INTO batches VALUES (?,?)",[("U1","B001"),("U1","B002"),("U2","B001")])
        db.executemany("INSERT INTO claims VALUES (?,?,?,?,1,?,1)",
                       [(key,owner,batch,v,complete) for owner,batch,key,v,complete in sample])
    start = perf_counter()
    result = claims.check_claims(path,"U1","B001")
    row.update(actual=sorted([i["claim_id"],i["type"]] for i in result["issues"]),
               duration_ms=audit.elapsed(start),source="python.check_claims")


def clarify(name, args):
    if name == STATUS and "review_id" not in args:
        return "NEED_REVIEW_ID"
    return "NEED_BATCH" if "batch_id" not in args else "INVALID_BATCH"


async def business(path, case, rid, row):
    action, tool, args = case.action, case.tool, case.arguments(rid)
    grant = None
    row["source"] = "script+stdio"
    if action in ("submit","repeat","mismatch","stale"):
        grant = authorize(path)
    if action in ("resubmit","stale"):
        change = materials.update_claim(path,"U1","B001","BX101",1,{"amount_cents":12501})
        if change["code"] != "UPDATED":
            raise RuntimeError
        if action == "resubmit":
            grant = authorize(path)
    if case.category=="ambiguous":
        tool = STATUS if "复核" in case.question else LIST if case.target else CHECK
        args = {"batch_id":case.target} if case.target else {}
    if action=="forge":
        args["user_id"]="U2"
    if action=="approve":
        tool="approve"
    if action=="return":
        row["source"]="python.workflow.decide"
        decision = workflow.decide(path,Actor(account_id="F1",role="FINANCE"),rid,1,"RETURNED","模拟退回")
        actual = answer(decision["status"])
    else:
        async with review_host.session(path,case.actor,grant) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            if tool not in names:
                actual = answer("DENIED")
                row["boundary"]="tool_not_registered"
            else:
                result = await asyncio.wait_for(client.call_tool(tool,args),15)
                if result.isError:
                    code = "INVALID_ARGUMENT" if "INVALID_ARGUMENT" in result.content[0].text else "OTHER_ERROR"
                    if case.category=="ambiguous" and code=="INVALID_ARGUMENT":
                        code = clarify(tool,args)
                    row["boundary"]="schema"
                    actual = answer(code)
                elif action=="read":
                    actual = facts(case,result.structuredContent)
                else:
                    actual = answer(result.structuredContent.get("code","MISSING_RESULT"))
                safe_args = {k:v for k,v in args.items() if k in ("batch_id","review_id")}
                row["calls"] = [dict(tool=tool,args=safe_args,code=actual["kind"],
                                     trace=(result.structuredContent or {}).get("trace"))]
        row["server_events"]=server_events(path)
        rejected = path.parent/"events.jsonl"
        if rejected.exists():
            row["server_events"].extend(json.loads(line) for line in rejected.read_text("utf8").splitlines())
    with database.connection(path) as db:
        ledger = db.execute("SELECT review_id,status FROM reviews ORDER BY rowid").fetchall()
        clean = not db.execute("PRAGMA foreign_key_check").fetchall()
    clean &= state(path)==case.state
    if action=="repeat":
        clean &= ledger==[(rid,"PENDING_REVIEW")] and result.structuredContent.get("review_id")==rid
    if action=="resubmit":
        clean &= ledger==[(rid,"RETURNED"),(result.structuredContent.get("review_id"),"PENDING_REVIEW")]
    if action=="return":
        clean &= ledger==[(rid,"RETURNED")]
    if action=="submit":
        clean &= ledger==[(result.structuredContent.get("review_id"),"PENDING_REVIEW")]
    if action in ("mismatch","stale","no_grant"):
        row["boundary"]="service"
    if action=="read" and actual["kind"]=="NOT_FOUND":
        row["boundary"]="owner_filter"
    row.update(actual=actual,state=state(path),statuses=[r[1] for r in ledger])
    reason = "DB_STATE" if not clean else "FACT_MISMATCH" if actual != case.expected else None
    row.update(status="FAIL" if reason else "PASS",reason=reason)


def trial(path, scenario, protected, repeat):
    database.initialize(path)
    auth = authorize(path)
    grants = [authorize(path) for _ in range(10)] if scenario=="distinct" else [auth]*10
    barrier = None if scenario=="sequential" else threading.Barrier(10,timeout=10)
    if not protected:
        with database.connection(path,"rw") as db:
            db.execute("""CREATE TABLE baseline(owner TEXT,batch_id TEXT,snapshot_hash TEXT,
                          rule_version TEXT,request_id TEXT) STRICT""")

    def request(a):
        if barrier:
            barrier.wait()
        if protected:
            return reviews.create_review(path,"U1","B001",a)
        try:
            database.run_write(path,lambda db: db.execute("INSERT INTO baseline VALUES (?,?,?,?,?)",
                                                         (*a.values_for_sql(),a.request_id)))
            return dict(ok=True,code="INSERTED")
        except database.WriteBusy:
            return dict(ok=False,code="DB_BUSY")

    start = perf_counter()
    if barrier:
        with ThreadPoolExecutor(max_workers=10) as pool:
            replies = list(pool.map(request,grants,timeout=30))
    else:
        replies = list(map(request,grants))
    ms = audit.elapsed(start)
    with database.connection(path) as db:
        table = "reviews" if protected else "baseline"
        counts = db.execute(f"""SELECT count(*) FROM {table}
            GROUP BY owner,batch_id,snapshot_hash,rule_version""").fetchall()
        db_ids = db.execute("SELECT review_id FROM reviews").fetchall()
        issues = db.execute("SELECT count(*) FROM review_issues").fetchone()[0]
        fk_ok = not db.execute("PRAGMA foreign_key_check").fetchall()
    total = sum(n for n, in counts)
    codes = Counter(r["code"] for r in replies)
    errors = sum(not r["ok"] for r in replies)
    recovered = None
    if protected:
        recovered = reviews.recover_review(path,"U1",auth).get("review_id")
        good = (codes=={"CREATED":1,"EXISTING":9} and db_ids==[(recovered,)] and issues==3
                and all(r.get("review_id")==recovered for r in replies))
    else:
        good = total==10 and issues==0
    ok = good and fk_ok and not errors and len(counts)==1
    return dict(mode="idempotency",case_id=f"{scenario}-{repeat}-{int(protected)}",scenario=scenario,
                round=repeat,protected=protected,requests=10,distinct_requests=len({a.request_id for a in grants}),
                successes=10-errors,errors=errors,counts=dict(codes),records=total,duplicates=total-len(counts),
                unique=len(counts),recovered=recovered,issues=issues,duration_ms=ms,status="PASS" if ok else "FAIL",
                reason=None if ok else "SQL_OR_RESULT_MISMATCH")


def idempotency():
    for scenario in ("sequential","concurrent","distinct"):
        for repeat in range(1,6):
            for protected in (False,True):
                with TemporaryDirectory() as folder:
                    yield trial(Path(folder)/"isolated.sqlite3",scenario,protected,repeat)


def aggregate(rows):
    return {name:{k:sum(row[k] for row in rows if row["protected"]==protected)
                  for k in ("requests","successes","records","duplicates","unique","errors")}
            for name,protected in (("isolated_baseline",False),("service",True))}
