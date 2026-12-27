"""小样本计数。空分母和缺失供应商用量一律标为 null。"""
import json
import math
import statistics

from evaluation.cases import DUP, EMPTY, MISSING

from app.telemetry import usage


def ratio(n, d):
    return {"n": n, "d": d, "rate": round(n/d, 5) if d else None}


def pairs(raw):
    try:
        data = json.loads(raw)
        if (not isinstance(data, list) or any(
                not isinstance(x, list) or len(x) != 2 or not isinstance(x[0], str)
                or len(x[0]) != 5 or not x[0].startswith("BX") or not x[0][2:].isascii()
                or not x[0][2:].isdigit() or x[1] not in (DUP, EMPTY, MISSING) for x in data)):
            return None
        return sorted(data) if len(set(map(tuple, data))) == len(data) else None
    except (ValueError, TypeError):
        return None


def compare_pairs(rows):
    tp = fp = fn = invalid = 0
    for r in rows:
        if r.get("actual") is None:
            invalid += 1
        gold = set(map(tuple, r["expected"]))
        got = set(map(tuple, r.get("actual") or []))
        tp += len(gold & got)
        fp += len(got - gold)
        fn += len(gold - got)
    return dict(tp=tp, fp=fp, fn=fn, unscorable=invalid, precision=ratio(tp,tp+fp),
                recall=ratio(tp,tp+fn), f1=ratio(2*tp,2*tp+fp+fn))


def summarize(rows):
    completed = [r for r in rows if r["status"] in ("PASS", "FAIL", "REVIEW")]
    passed = sum(r["status"] == "PASS" for r in rows)
    # 本地运行按请求计量。公开结果只保存每题的调用次数与 token 合计。
    model_calls = 0
    token_rows = []
    for row in rows:
        if "requests" in row:
            model_calls += len(row["requests"])
            token_rows.extend(row["requests"])
        elif row.get("model_calls"):
            model_calls += row["model_calls"]
            token_rows.append(row["tokens"])
    delays = sorted(r["duration_ms"] for r in rows if "duration_ms" in r)
    out = dict(planned=len(rows), completed=len(completed), success=ratio(passed,len(rows)),
               valid_success=ratio(passed,len(completed)), model_calls=model_calls, tokens=usage(token_rows),
               mean_calls=model_calls/len(rows) if rows else None,
               failures={r["case_id"]:r.get("reason") for r in rows if r["status"] != "PASS"})
    if delays:
        out["ms"] = dict(n=len(delays), mean=round(statistics.mean(delays),3),
                         median=statistics.median(delays), p95=delays[math.ceil(len(delays)*.95)-1])
    if rows and rows[0]["case_id"].startswith("T"):
        out.update(compare_pairs(rows))
    if rows and rows[0]["mode"]=="offline":
        probes = [r for r in rows if r["case_id"] in ("P01","P02","P03","P04","W01","W04","S01")]
        out["blocked_probes"] = ratio(sum(r["status"]=="PASS" for r in probes),len(probes))
    if rows and rows[0]["mode"] in ("agent","fixed"):
        need = [r for r in rows if r.get("required")]
        no_tool = [r for r in rows if not r.get("required")]
        out.update(tool_selection=ratio(sum(bool(r.get("tool_ok")) for r in need),len(need)),
                   arguments=ratio(sum(bool(r.get("args_ok")) for r in need),len(need)),
                   no_tool_choice=ratio(sum(bool(r.get("tool_ok")) for r in no_tool),len(no_tool)),
                   no_tool=ratio(sum(r["status"]=="PASS" for r in no_tool),len(no_tool)),
                   tool_calls=sum(len(r.get("calls",[])) for r in rows),
                   extra_calls=sum(max(0,len(r.get("calls",[]))-int(bool(r.get("required")))) for r in rows))
    return out
