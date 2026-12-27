"""复核业务服务。只有可信宿主可以提供 Grant，MCP 参数不接受它。"""
import hashlib
import json
import sqlite3
from pathlib import Path
from time import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.database import CommitUnknown, WriteBusy, connection, run_write
from app.tools import claims

RULE_VERSION = "claims-v1"
ReviewID = Annotated[str, Field(strict=True, pattern=r"^R[0-9a-f]{32}$")]
validate_review = TypeAdapter(ReviewID).validate_python


class ReviewKey(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)
    owner: Literal["U1", "U2"]
    batch_id: claims.Batch
    snapshot_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    rule_version: str = Field(min_length=1)

    def values_for_sql(self):
        return self.owner, self.batch_id, self.snapshot_hash, self.rule_version


class Grant(ReviewKey):
    expires_at: float
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")


MESSAGES = {
    "CREATED": "已创建人工复核申请",
    "EXISTING": "已有相同复核申请",
    "FOUND": "已找到复核记录",
    "UNCONFIRMED": "需要本地用户明确确认",
    "SCOPE_MISMATCH": "确认范围不匹配",
    "EXPIRED": "确认已过期，请重新核验确认",
    "MATERIAL_CHANGED": "材料已变化，请重新核验确认",
    "RULE_CHANGED": "规则已变化，请重新核验确认",
    "NOT_FOUND": "当前用户未找到该记录或批次",
    "EMPTY_BATCH": "空批次无法提交",
    "NO_ISSUES": "未发现异常，无需人工复核",
    "INVALID_ARGUMENT": "输入参数无效",
    "DB_UNAVAILABLE": "数据库暂不可用，请稍后查询",
    "INTERNAL_ERROR": "复核服务异常，请查询记录后再试",
    "UNKNOWN": "提交结果尚未确认，请用原始业务键恢复查询",
    "NOT_SENT": "复核请求尚未发出，请检查本地存储及服务连接",
}


def result(code, **fields):
    return dict(code=code, ok=code in {"CREATED", "EXISTING", "FOUND"},
                created=code == "CREATED", message=MESSAGES[code], **fields)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def snapshot(owner, batch):
    rows = sorted(batch["claims"], key=lambda r: r["claim_id"])
    payload = {"owner": owner, "batch_id": batch["batch_id"], "claims": rows}
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def preview(path, owner, batch_id):
    with connection(path) as db:
        batch = claims.read_batch(db, owner, batch_id)
    report = claims.evaluate(claims.project(batch))
    if not report["found"]:
        return report
    return dict(**report, claims=batch["claims"], issue_count=len(report["issues"]),
                snapshot_hash=snapshot(owner, batch), rule_version=RULE_VERSION)


def read_status(db, owner, review_id, code):
    row = db.execute("""
        SELECT review_id,batch_id,status,created_at,checked,issue_count
        FROM reviews WHERE owner=? AND review_id=?
    """, (owner, review_id)).fetchone()
    if row is None:
        return result("NOT_FOUND")
    rows = db.execute("""
        SELECT claim_id,issue_type,reason,evidence FROM review_issues
        WHERE review_id=? ORDER BY claim_id,issue_type
    """, (review_id,)).fetchall()
    issues = [dict(claim_id=key, type=kind, reason=reason, evidence=json.loads(evidence))
              for key, kind, reason, evidence in rows]
    if len(issues) != row[5]:
        raise ValueError("异常明细数量不符")
    return result(code, review_id=row[0], batch_id=row[1], status=row[2],
                  created_at=row[3], checked=row[4], issue_count=row[5], issues=issues)


def get_review_status(path: Path, owner: str, review_id: ReviewID):
    try:
        validate_review(review_id)
        with connection(path) as db:
            return read_status(db, owner, review_id, "FOUND")
    except ValidationError:
        return result("INVALID_ARGUMENT")
    except sqlite3.OperationalError:
        return result("DB_UNAVAILABLE")
    except (ValueError, sqlite3.Error):
        return result("INTERNAL_ERROR")


def _lookup(db, key):
    return db.execute("""
        SELECT review_id FROM reviews
        WHERE owner=? AND batch_id=? AND snapshot_hash=? AND rule_version=?
    """, key.values_for_sql()).fetchone()


def recover_review(path: Path, owner: str, key: ReviewKey):
    """只读恢复首次确认的业务对象，不依赖当前材料、规则或授权有效期。"""
    if owner != key.owner:
        return result("NOT_FOUND")
    try:
        with connection(path) as db:
            row = _lookup(db, key)
            return read_status(db, owner, row[0], "FOUND") if row else result("NOT_FOUND")
    except (ValueError, sqlite3.Error):
        return result("UNKNOWN")


def create_review(path: Path, owner: str, batch_id: claims.Batch, grant: Grant | None = None):
    try:
        claims.validate_batch(batch_id)
    except ValidationError:
        return result("INVALID_ARGUMENT")
    if not isinstance(grant, Grant):
        return result("UNCONFIRMED", batch_id=batch_id)
    if (owner, batch_id) != (grant.owner, grant.batch_id):
        return result("SCOPE_MISMATCH", batch_id=batch_id)
    if time() >= grant.expires_at:
        return result("EXPIRED", batch_id=batch_id)
    if grant.rule_version != RULE_VERSION:
        return result("RULE_CHANGED", batch_id=batch_id)

    def submit(db):
        batch = claims.read_batch(db, owner, batch_id)
        if not batch["found"]:
            return result("NOT_FOUND", batch_id=batch_id)
        if not batch["claims"]:
            return result("EMPTY_BATCH", batch_id=batch_id)
        if grant.rule_version != RULE_VERSION:
            return result("RULE_CHANGED", batch_id=batch_id)
        if grant.snapshot_hash != snapshot(owner, batch):
            return result("MATERIAL_CHANGED", batch_id=batch_id)
        report = claims.evaluate(claims.project(batch))
        if time() >= grant.expires_at:
            return result("EXPIRED", batch_id=batch_id)
        if not report["issues"]:
            return result("NO_ISSUES", batch_id=batch_id, checked=report["checked"], issue_count=0)
        return _persist(db, grant, report)

    try:
        return run_write(path, submit)
    except WriteBusy as exc:
        if time() >= grant.expires_at:
            return result("EXPIRED", batch_id=batch_id)
        return dict(exc.result(), batch_id=batch_id, created=False)
    except CommitUnknown:
        restored = recover_review(path, owner, grant)
        return restored if restored["ok"] else result("UNKNOWN", batch_id=batch_id)
    except sqlite3.OperationalError:
        return result("DB_UNAVAILABLE", batch_id=batch_id)
    except (sqlite3.Error, ValueError):
        return result("INTERNAL_ERROR", batch_id=batch_id)


def _persist(db, grant, report):
    key = grant.values_for_sql()
    review_id = "R" + uuid4().hex
    inserted = db.execute("""
        INSERT INTO reviews(review_id,owner,batch_id,snapshot_hash,rule_version,
                            checked,issue_count,first_request_id)
        VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(owner,batch_id,snapshot_hash,rule_version) DO NOTHING
        RETURNING review_id
    """, (review_id, *key, report["checked"], len(report["issues"]), grant.request_id)).fetchone()
    if not inserted:
        existing = _lookup(db, grant)
        if existing is None:
            raise ValueError("未找到冲突记录")
        return read_status(db, grant.owner, existing[0], "EXISTING")
    db.executemany("""
        INSERT INTO review_issues(review_id,claim_id,issue_type,reason,evidence)
        VALUES (?,?,?,?,?)
    """, [(review_id, i["claim_id"], i["type"], i["reason"], canonical(i["evidence"]))
          for i in report["issues"]])
    return read_status(db, grant.owner, review_id, "CREATED")
