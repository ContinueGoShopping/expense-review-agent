import json
import secrets

from app import database, reviews, workflow
from app.auth import Actor, provision
from evaluation.cases import CHECK, DUP, EMPTY, LIST, MISSING, STATUS, answer
from scripts.review_host import confirm


def authorize(path, batch="B001", actor="U1"):
    return confirm(actor, reviews.preview(path, actor, batch), lambda _: "确认提交 "+batch)


def prepare(path, case):
    database.initialize(path)
    if case.action == "return" or case.setup in ("reviewed","returned"):
        provision(path, {"F1": secrets.token_urlsafe(24)})
    if case.setup == "seed":
        return None
    who, batch = ("U2","B900") if case.setup == "foreign" else ("U1","B001")
    rid = reviews.create_review(path, who, batch, authorize(path,batch,who))["review_id"]
    if case.setup in ("reviewed","returned"):
        workflow.decide(path, Actor(account_id="F1",role="FINANCE"),rid,1,case.setup.upper(),"模拟核对")
    return rid


def state(path):
    with database.connection(path) as db:
        return db.execute("""SELECT (SELECT count(*) FROM reviews),(SELECT count(*) FROM review_issues),
            (SELECT count(*) FROM review_actions),sum(version-1) FROM claims""").fetchone()


def facts(case, data):
    if (data.get("found") is False or data.get("code") == "NOT_FOUND") and any(
            data.get(k) for k in ("claims","issues","owner","review_id","status","checked","issue_count")):
        return answer("UNEXPECTED_PRIVATE_DATA")
    if case.tool == STATUS:
        return answer("STATUS", data["batch_id"], data["status"]) if data.get("ok") else answer(data["code"])
    if not data.get("found"):
        return answer("NOT_FOUND", data.get("batch_id"))
    batch = data["batch_id"]
    if case.tool == LIST:
        rows = data["claims"]
        if case.case_id == "Q02":
            return answer("TOTAL",batch,[len(rows),sum(item["amount_cents"] for item in rows)])
        return answer("LIST",batch,sorted(item["claim_id"] for item in rows))
    if case.tool == CHECK:
        if case.case_id == "E04":
            return answer("TYPES",batch,sorted(i["type"] for i in data["issues"] if i["claim_id"]=="BX105"))
        kind, code = {"E01": ("MISSING",MISSING), "E03": ("EMPTY",EMPTY)}.get(case.case_id,("DUPLICATE",DUP))
        return answer(kind,batch,sorted(i["claim_id"] for i in data["issues"] if i["type"]==code))
    raise ValueError


def server_events(path):
    log = path.parent/"server.jsonl"
    return [json.loads(line) for line in log.read_text("utf8").splitlines()] if log.exists() else []
