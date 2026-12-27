"""仅在宿主安装 HTTPX 钩子，按网络请求计数，丢弃内容和请求头。"""
import json
import re
from collections import Counter, defaultdict
from time import perf_counter
from uuid import uuid4

from app import audit
from app.audit import elapsed


class Budget:
    def __init__(self, limit=50):
        self.limit = min(50, limit)
        self.calls = []
        self.blocked = None
        self.failures = 0

    def bind(self, sdk, per_task):
        # nanobot 0.5.1 的原生智谱适配器持有 OpenAI SDK，后者使用 httpx。
        client = sdk._client
        client.event_hooks["request"].append(lambda request: self.before(request, per_task))
        client.event_hooks["response"].append(self.after)

    async def before(self, request, per_task):
        if self.blocked or len(self.calls) >= self.limit or len(per_task) >= 3:
            raise RuntimeError("API_BUDGET")
        if request.url.host != "open.bigmodel.cn" or request.url.scheme != "https":
            raise RuntimeError("API_TARGET")
        record = dict(round=len(per_task)+1, input_tokens=None, output_tokens=None, total_tokens=None)
        self.calls.append(record)
        per_task.append(record)
        request.extensions["expense_meter"] = (record, perf_counter())

    async def after(self, response):
        row, start = response.request.extensions["expense_meter"]
        row["http_status"] = response.status_code
        # 仅限本地短会话，缓冲本轮响应，SDK 随后照常读取包括 SSE 的内容。
        try:
            raw = await response.aread()
        finally:
            row["duration_ms"] = elapsed(start)
        if response.status_code != 200:
            return
        lines = [x[5:].strip() for x in raw.splitlines() if x.startswith(b"data:")]
        for line in lines or [raw]:
            try:
                source = json.loads(line).get("usage") or {}
                for key, wire in (("input_tokens","prompt_tokens"),("output_tokens","completion_tokens"),
                                  ("total_tokens","total_tokens")):
                    if type(source.get(wire)) is int:
                        row[key] = source[wire]
            except (ValueError, AttributeError):
                continue

    def finish(self, requests, failure=None):
        code = requests[-1].get("http_status") if requests else None
        if code in (401,403,404):
            self.blocked = f"HTTP_{code}"
        if code and code >= 400:
            failure = f"HTTP_{code}"
        elif requests and not code and failure == "MODEL_ERROR":
            failure = "NETWORK"
        if failure and (not code or code >= 400 or failure in ("TIMEOUT","NETWORK")):
            self.failures += 1
            if self.failures >= 2:
                self.blocked = self.blocked or failure
        else:
            self.failures = 0
        if len(self.calls) >= self.limit:
            self.blocked = self.blocked or "API_BUDGET"
        return failure


TOKENS = ("input_tokens", "output_tokens", "total_tokens")


def usage(rows):
    return {k: sum(r[k] for r in rows) if rows and all(r.get(k) is not None for r in rows)
            else None for k in TOKENS}


def linked(events, name, data, actor):
    return any(e.get("tool") == name and e["trace"] == data.get("trace") and e.get("actor_id") == actor
               and all(e.get(key) == data.get(key) for key in ("batch_id","claim_id","review_id"))
               for e in events)


def chain(messages, events, actor):
    replies = defaultdict(list)
    requests = Counter()
    for pos, msg in enumerate(messages):
        if msg.get("role") == "tool":
            replies[msg.get("tool_call_id")].append((pos, msg.get("content")))
        elif msg.get("role") == "assistant":
            requests.update(c.get("id") for c in msg.get("tool_calls") or [])
    calls, seen = [], set()
    turn = 0
    for pos, msg in enumerate(messages):
        if msg.get("role") != "assistant":
            continue
        turn += 1
        for call in msg.get("tool_calls") or []:
            fn, cid = call["function"], call.get("id")
            name = fn["name"].removeprefix("mcp_expense_")
            known = ("list_claims", "check_claims", "get_review_status", "get_claim_status")
            item = dict(round=turn, tool=name if name in known else "unknown", linked=False, args=None)
            if re.fullmatch(r"call_[\w-]{1,80}",cid or ""):
                item["tool_call_id"] = cid
            calls.append(item)
            try:
                args = json.loads(fn["arguments"])
                key, pattern = {
                    "get_review_status": ("review_id",r"R[0-9a-f]{32}"),
                    "get_claim_status": ("claim_id",r"BX[0-9]{3}"),
                }.get(name, ("batch_id",r"B[0-9]{3}"))
                if set(args)=={key} and re.fullmatch(pattern,args[key]):
                    item["args"] = args
                if ("tool_call_id" not in item or item["args"] is None or requests[cid] != 1
                        or len(replies[cid]) != 1 or replies[cid][0][0] <= pos):
                    continue
                data = json.loads(replies[cid][0][1])
                trace = data["trace"]
                if data.get(key) != args[key] or trace in seen or not re.fullmatch("[0-9a-f]{32}", trace):
                    continue
                event, = [e for e in events if e.get("trace") == trace]
                if linked([event],name,data,actor):
                    item.update(trace=trace, linked=True, code=event["code"],
                                duration_ms=event["duration_ms"])
                    seen.add(trace)
            except (KeyError,ValueError,TypeError,AttributeError):
                pass
    return calls


def record(folder, row):
    base = dict(case_id=row["case_id"], request_id=row["request_id"], actor_id=row.get("actor"),
                entrypoint=row["mode"], model=row.get('model') if row["requests"] else None)
    ok = True
    for request in row["requests"]:
        ok &= audit.emit(folder,"model_round",**base,**request)
    for call in row.get("calls",[]):
        ok &= audit.emit(folder,"tool_link",**base,**call,**(call.get("args") or {}))
    return ok & audit.emit(folder,"task",**base,code=row["status"],duration_ms=row.get("duration_ms"),
                           model_calls=len(row["requests"]),**usage(row["requests"]))


async def measured(provider, model, actor, folder, run, *, budget=None):
    """旧演示入口共用的单任务计量，保留原 AgentRunner 的结果对象。"""
    path = folder / "server.jsonl"
    offset = path.stat().st_size if path.exists() else 0
    row = dict(request_id=uuid4().hex, mode="agent", model=model, actor=actor,
               case_id=None, status="ERROR", requests=[])
    start = perf_counter()
    try:
        meter = budget if budget is not None else Budget()
        meter.bind(await provider._ensure_client(), row["requests"])
        result = await run()
        row["duration_ms"] = audit.elapsed(start)
        events = audit.since(path, offset)
        row["calls"] = chain(result.messages, events, actor)
        if not result.error and result.stop_reason == "completed":
            row["status"] = "COMPLETED"
        return result, events
    finally:
        row.setdefault("duration_ms", audit.elapsed(start))
        if not record(folder, row):
            import sys
            print("审计写入失败", file=sys.stderr)
        await provider.aclose()
