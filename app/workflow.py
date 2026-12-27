"""HTTP 业务授权与人工处理。所有读操作使用同一连接的一致视图。"""
from contextlib import contextmanager

from app import reviews
from app.auth import Problem, active
from app.database import connection, run_write
from app.tools.claims import read_batch

# 身份与角色均由数据库取得。财务只能查看已提交批次的相关材料。
SCOPE = """
    ((:role='EMPLOYEE' AND r.owner=:actor)
     OR (:role='FINANCE' AND EXISTS (
       SELECT 1 FROM finance_scope s WHERE s.finance_id=:actor AND s.owner=r.owner)))
"""
COLUMNS = """r.review_id,r.owner,r.batch_id,r.status,r.version,
             r.created_at,r.checked,r.issue_count"""


def params(actor):
    return dict(actor=actor.account_id, role=actor.role)


@contextmanager
def reading(path, actor):
    with connection(path) as db:
        db.execute("BEGIN")
        active(db, actor.account_id, actor.role)
        yield db


def rows(db, query, values):
    cursor = db.execute(query, values)
    names = [col[0] for col in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def batches(path, actor):
    with reading(path, actor) as db:
        active(db, actor.account_id, "EMPLOYEE")
        return [row[0] for row in db.execute(
            "SELECT batch_id FROM batches WHERE owner=? ORDER BY batch_id", (actor.account_id,))]


def list_claims(path, actor, batch=None, limit=1, offset=0, claim_id=None):
    with reading(path, actor) as db:
        return rows(db, """
            SELECT c.owner,c.batch_id,c.claim_id,c.amount_cents,c.voucher,c.materials_complete,c.version
            FROM claims c WHERE
            ((:role='EMPLOYEE' AND c.owner=:actor) OR
             (:role='FINANCE' AND EXISTS (
                 SELECT 1 FROM reviews r JOIN finance_scope s ON s.owner=r.owner
                 WHERE s.finance_id=:actor AND r.owner=c.owner AND r.batch_id=c.batch_id)))
            AND (:batch IS NULL OR c.batch_id=:batch)
            AND (:claim IS NULL OR c.claim_id=:claim)
            ORDER BY c.owner,c.batch_id,c.claim_id LIMIT :limit OFFSET :offset
        """, dict(**params(actor), batch=batch, claim=claim_id, limit=limit, offset=offset))


def list_reviews(path, actor, batch, status, limit, offset):
    with reading(path, actor) as db:
        return rows(db, f"""
            SELECT {COLUMNS} FROM reviews r WHERE {SCOPE}
            AND (:batch IS NULL OR r.batch_id=:batch)
            AND (:status IS NULL OR r.status=:status)
            ORDER BY r.created_at DESC,r.review_id DESC LIMIT :limit OFFSET :offset
        """, dict(**params(actor), batch=batch, status=status, limit=limit, offset=offset))


def _record(db, actor, review_id):
    found = rows(db, f"""
        SELECT {COLUMNS},r.snapshot_hash,r.rule_version,a.reviewer_id,a.reviewed_at,a.comment
        FROM reviews r LEFT JOIN review_actions a ON a.review_id=r.review_id
        WHERE r.review_id=:rid AND {SCOPE}
    """, dict(**params(actor), rid=review_id))
    if not found:
        raise Problem(404, "NOT_FOUND")
    return found[0]


def _basis(db, row):
    batch = read_batch(db, row["owner"], row["batch_id"])
    row["materials_current"] = reviews.snapshot(row["owner"], batch) == row["snapshot_hash"]
    row["rules_current"] = row["rule_version"] == reviews.RULE_VERSION
    row["current_claims"] = batch["claims"]


def _detail(db, row):
    _basis(db, row)
    row["issues"] = reviews.read_status(db, row["owner"], row["review_id"], "FOUND")["issues"]
    return row


def detail(path, actor, review_id):
    with reading(path, actor) as db:
        return _detail(db, _record(db, actor, review_id))


def decide(path, actor, review_id, expected_version, decision, comment):
    comment = comment.strip()
    if decision not in ("REVIEWED", "RETURNED") or (decision == "RETURNED" and not comment):
        raise Problem(422, "INVALID_DECISION")

    def apply(db):
        current = active(db, actor.account_id, "FINANCE")
        row = _record(db, current, review_id)
        if row["status"] != "PENDING_REVIEW":
            raise Problem(409, "ALREADY_PROCESSED")
        if row["version"] != expected_version:
            raise Problem(409, "VERSION_CONFLICT")
        if decision == "REVIEWED":
            _basis(db, row)
            if not row["materials_current"]:
                raise Problem(409, "MATERIAL_CHANGED")
            if not row["rules_current"]:
                raise Problem(409, "RULE_CHANGED")
        changed = db.execute("""
            UPDATE reviews SET status=?
            WHERE review_id=? AND status='PENDING_REVIEW' AND version=?
        """, (decision, review_id, expected_version))
        if changed.rowcount != 1:
            raise Problem(409, "VERSION_CONFLICT")
        action = db.execute("""
            INSERT INTO review_actions(review_id,reviewer_id,decision,comment) VALUES (?,?,?,?)
        """, (review_id, current.account_id, decision, comment))
        if action.rowcount != 1:
            raise Problem(500, "INTERNAL_ERROR")
        return _detail(db, _record(db, current, review_id))

    return run_write(path, apply)
