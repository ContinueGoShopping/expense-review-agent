"""仅记录受控字段。文件与业务事务独立，写入失败通过返回值通知调用者。"""
import json
import os
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4

from filelock import FileLock

MAX_BYTES = 2 * 1024 * 1024
context = ContextVar("expense_audit", default=None)
PATTERNS = {
    "actor_id": r"[UF][12]", "actor_role": r"EMPLOYEE|FINANCE",
    "request_id": r"[0-9a-f]{32}", "trace": r"[0-9a-f]{32}",
    "tool_call_id": r"call_[\w-]{1,80}", "case_id": r"[A-Z]\d{2}",
    "claim_id": r"BX\d{3}", "batch_id": r"B\d{3}", "review_id": r"R[0-9a-f]{32}",
    "method": r"GET|PATCH|POST|DELETE|PUT|HEAD|OPTIONS", "route": r"/[a-z0-9_/{\}.-]{0,100}",
    "tool": r"get_claim_status|check_claims|list_claims|get_review_status|create_review|unknown",
    "model": r"glm-[\d.-]+flash", "entrypoint": r"http|mcp|agent|host|prompt|offline|fixed|rules",
    "authorization": r"allowed|denied|public|invalid", "code": r"[A-Z_]{1,48}",
    "error_type": r"[A-Za-z_]{1,48}", "status": r"待审核|材料不完整|已完成初审",
}
NUMBERS = {"http_status", "duration_ms", "model_calls", "input_tokens", "output_tokens",
           "total_tokens", "round", "found"}


def elapsed(start):
    return round((perf_counter()-start)*1000, 3)


def since(path, offset):
    """读本次会话新增事件，兼容写入途中发生一次轮转。"""
    if not path.exists():
        return []
    with FileLock(str(path)+".lock", timeout=1):
        previous = path.with_suffix(".jsonl.1")
        data = path.read_bytes()
        if previous.exists() and offset and (offset >= MAX_BYTES or len(data) < offset):
            data = previous.read_bytes() + data
        return [json.loads(line) for line in data[offset:].splitlines()]


def annotate(**fields):
    # 一个请求一个字典，线程池中复制的上下文指向同一请求。
    current = context.get()
    if current is not None:
        current.update(fields)


def _append(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path)+".lock", timeout=1):
        if path.exists() and path.stat().st_size >= MAX_BYTES:
            path.replace(path.with_suffix(".jsonl.1"))
        with path.open("a", encoding="utf8") as out:
            out.write(json.dumps(row, ensure_ascii=False, allow_nan=False)+"\n")


def emit(folder, event_type, **fields):
    try:
        if event_type not in {"http_request", "mcp_tool", "mcp_rejected", "response_missing",
                              "recovery", "model_round", "tool_link", "task"}:
            return False
        now = datetime.now(timezone.utc).isoformat()
        row = dict(timestamp=now, utc=now, pid=os.getpid(), event_type=event_type)
        for key, value in fields.items():
            if key in PATTERNS and isinstance(value, str) and re.fullmatch(PATTERNS[key], value):
                row[key] = value
            if key in NUMBERS and (value is None or isinstance(value, (int, float))):
                row[key] = value
        if "tool" in row:
            row["tool_name"] = row["tool"]
        target = "server.jsonl" if event_type == "mcp_tool" else "events.jsonl"
        _append(folder / target, row)
        return True
    except Exception:
        return False


def mcp(folder, name, owner, start, data, request_id=None):
    data.setdefault("trace", uuid4().hex)
    code = data.get("reason") or data.get("code") or ("NOT_FOUND" if data.get("found") is False else "OK")
    denied = code in {"UNCONFIRMED", "EXPIRED", "SCOPE_MISMATCH", "NOT_FOUND",
                      "MATERIAL_CHANGED", "RULE_CHANGED"}
    if not emit(folder, "mcp_tool", tool=name, actor_id=owner, actor_role="EMPLOYEE" if owner else None,
                entrypoint="mcp", authorization="denied" if denied else "allowed",
                duration_ms=elapsed(start), code=code, request_id=request_id, trace=data["trace"],
                error_type=code if code in {"DB_BUSY", "DB_UNAVAILABLE", "INTERNAL_ERROR"} else None,
                batch_id=data.get("batch_id"), review_id=data.get("review_id"), claim_id=data.get("claim_id"),
                status=data.get("status"), found=data.get("found")):
        data["audit_warning"] = True
    return data
