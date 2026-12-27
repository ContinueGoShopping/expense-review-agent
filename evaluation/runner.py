"""默认只执行本地程序评测。每个样本使用单独的临时库。"""
import argparse
import asyncio
import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

from app import audit, database
from app.telemetry import Budget, record
from evaluation import metrics, online
from evaluation.cases import AGENT, CASES, PAIRED, READ, SAMPLES
from evaluation.shared import prepare, state

ROOT = database.DB.parents[1]
OUTPUT = ROOT/".runtime"/"evaluation"


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def git_commit():
    # 显式指定元数据目录，避免源码包位于其他仓库下时向上搜索。
    metadata = ROOT / ".git"
    try:
        if not metadata.exists():
            return None
        result = subprocess.run(
            ["git", "--git-dir", str(metadata), "rev-parse", "--short", "--verify", "HEAD^{commit}"],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value.decode("ascii") if re.fullmatch(rb"[0-9a-f]{4,64}", value) else None


def revision():
    digest = hashlib.sha256()
    for folder in ("app","scripts","evaluation"):
        for file in sorted((ROOT/folder).rglob("*.py")):
            digest.update(file.relative_to(ROOT).as_posix().encode())
            digest.update(file.read_bytes().replace(b"\r\n", b"\n"))
    return {"base": git_commit(), "source_sha256": digest.hexdigest()}


def report(rows):
    summary = {}
    for name in sorted({r["mode"] for r in rows}):
        subset = [r for r in rows if r["mode"]==name]
        if name=="idempotency":
            from evaluation.offline import aggregate
            summary[name] = aggregate(subset)
            continue
        summary[name] = metrics.summarize(subset)
        if name=="agent":
            summary["paired_agent"] = metrics.summarize([r for r in subset if r["case_id"] in PAIRED])
    return summary


def save(doc, folder):
    doc["summary"] = report(doc["rows"])
    doc["updated_at"] = timestamp()
    tmp = folder/"pending.json"
    tmp.write_text(json.dumps(doc,ensure_ascii=False,indent=2)+"\n", encoding="utf8")
    tmp.replace(folder/"results.json")


def plan(mode, selected):
    for case in CASES:
        if selected and selected != case.case_id:
            continue
        if (mode == "offline" or mode == "agent" and case.case_id in AGENT
                or mode == "fixed" and case.case_id in PAIRED):
            yield case
    if mode in ("prompt","rules"):
        yield from (s for s in SAMPLES if not selected or selected == s[0])


async def execute(mode, case, path, row, budget):
    if mode in ("prompt","rules"):
        _, sample, expected = case
        if mode == "prompt":
            await online.prompt(sample,row,budget)
        else:
            from evaluation.offline import rules
            rules(path,sample,row)
        if row["actual"]==expected:
            row["status"]="PASS"
        else:
            row.update(status="FAIL",reason="INVALID_STRUCTURE" if row["actual"] is None else "FACT_MISMATCH")
        return
    rid = prepare(path,case)
    row.update(question=case.question.replace("{review_id}",rid or ""),
               expected_args=case.arguments(rid), initial_state=state(path))
    if mode=="offline":
        from evaluation.offline import business
        await business(path,case,rid,row)
    else:
        await online.run_case(path,case,rid,row,budget,fixed=mode=="fixed")


async def run(modes, selected=None, limit=50):
    budget = Budget(limit)
    if any(m in ("agent","prompt") for m in modes):
        from scripts.settings import online_config
        if not online_config().key:
            budget.blocked = "CONFIGURATION"
    run_id = uuid4().hex
    folder = OUTPUT/run_id
    folder.mkdir(parents=True)
    doc = dict(run_id=run_id,started_at=timestamp(),revision=revision(),rows=[],modes=modes,
               api_requests=0, config=dict(model=online.MODEL,version=online.VERSION,temperature=0.1,max_tokens=768,
                           thinking=False,agent_tools=sorted(READ),agent_rounds=3,api_limit=budget.limit,
                           paired=PAIRED,agent_cases=AGENT,prompt_tools=[]))
    print(folder,flush=True)
    for mode in modes:
        if mode=="idempotency":
            from evaluation.offline import idempotency
            doc["rows"].extend(idempotency())
            save(doc,folder)
            continue
        for case in plan(mode,selected):
            cid = case[0] if isinstance(case,tuple) else case.case_id
            row = dict(case_id=cid, mode=mode, timestamp=timestamp(), request_id=uuid4().hex, requests=[])
            if isinstance(case, tuple):
                row.update(sample=case[1], expected=case[2])
            else:
                row.update(actor=case.actor, question=case.question, category=case.category, setup=case.setup,
                           expected=case.expected, expected_state=case.state, required=case.tool,
                           forbidden=case.forbidden)
            start = perf_counter()
            if budget.blocked and mode in ("agent","prompt"):
                row.update(status="BLOCKED",reason=budget.blocked)
            else:
                with TemporaryDirectory() as temp:
                    path = Path(temp)/"case.sqlite3"
                    try:
                        await execute(mode,case,path,row,budget)
                    except Exception as exc:
                        kind = type(exc).__name__
                        if "Timeout" in kind:
                            kind = "TIMEOUT"
                        elif "Connection" in kind:
                            kind = "NETWORK"
                        row.update(status="ERROR",reason=kind)
                        if path.exists():
                            row["state"]=state(path)
                    row.setdefault("duration_ms",audit.elapsed(start))
                if mode in ("agent","prompt"):
                    failure = budget.finish(row["requests"],row.get("reason") if row["status"]=="ERROR" else None)
                    if failure:
                        row.update(status="ERROR",reason=failure)
            row["tokens"]=metrics.usage(row["requests"])
            if row['requests']:
                row['model'] = online.MODEL
            if not record(folder,row):
                row["audit_warning"] = True
            doc["rows"].append(row)
            doc["api_requests"]=len(budget.calls)
            save(doc,folder)
            print(mode,cid,row["status"],row.get("reason"),len(budget.calls),flush=True)
    if not doc["rows"]:
        raise SystemExit("指定任务不适用该模式")
    return doc


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--mode",choices=["offline","fixed","rules","idempotency","agent","prompt","all-online"],
                        default="offline")
    parser.add_argument("--case")
    parser.add_argument("--online",action="store_true")
    parser.add_argument("--summary",type=Path)
    parser.add_argument("--budget",type=int,choices=range(1,51),default=50)
    args=parser.parse_args()
    if args.summary:
        print(json.dumps(report(json.loads(args.summary.read_text("utf8"))["rows"]),ensure_ascii=False,indent=2))
        return
    if args.mode in ("agent","prompt","all-online") and not args.online:
        parser.error("真实请求必须显式指定 --online")
    modes=["agent","prompt"] if args.mode=="all-online" else [args.mode]
    doc=asyncio.run(run(modes,args.case,args.budget))
    if any(r["status"]!="PASS" for r in doc["rows"]):
        raise SystemExit(1)


if __name__=="__main__":
    main()
