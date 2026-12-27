"""仅用于本地模拟数据。运行 python -m app.database 初始化。"""
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

DB = Path(__file__).resolve().parents[1] / ".runtime" / "claims.sqlite3"
DATA_DIR = Path(os.environ.get("EXPENSE_DATA_DIR") or DB.parent / "day05").resolve()
SERVICE_DB = DATA_DIR / "claims.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    user_id TEXT PRIMARY KEY, name TEXT NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS batches(
    owner TEXT NOT NULL REFERENCES users(user_id),
    batch_id TEXT NOT NULL,
    PRIMARY KEY(owner, batch_id)
) STRICT;
CREATE TABLE IF NOT EXISTS claims(
    claim_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    voucher TEXT,
    amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
    materials_complete INTEGER NOT NULL CHECK(materials_complete IN (0,1)),
    version INTEGER NOT NULL DEFAULT 1 CHECK(version > 0),
    FOREIGN KEY(owner, batch_id) REFERENCES batches(owner, batch_id)
) STRICT;
"""

REVIEW_SCHEMA = """
CREATE INDEX IF NOT EXISTS claims_batch ON claims(owner, batch_id, claim_id);
CREATE TABLE IF NOT EXISTS reviews(
    review_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL CHECK(length(snapshot_hash)=64),
    rule_version TEXT NOT NULL CHECK(length(rule_version)>0),
    status TEXT NOT NULL DEFAULT 'PENDING_REVIEW'
        CHECK(status IN ('PENDING_REVIEW','REVIEWED','RETURNED')),
    checked INTEGER NOT NULL CHECK(checked>0),
    issue_count INTEGER NOT NULL CHECK(issue_count>0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    first_request_id TEXT NOT NULL CHECK(length(first_request_id)>0),
    version INTEGER GENERATED ALWAYS AS
        (CASE WHEN status='PENDING_REVIEW' THEN 1 ELSE 2 END) STORED,
    FOREIGN KEY(owner,batch_id) REFERENCES batches(owner,batch_id),
    UNIQUE(owner,batch_id,snapshot_hash,rule_version)
) STRICT;
CREATE TABLE IF NOT EXISTS review_issues(
    review_id TEXT NOT NULL REFERENCES reviews(review_id),
    claim_id TEXT NOT NULL,
    issue_type TEXT NOT NULL CHECK(issue_type IN
        ('MISSING_MATERIALS','EMPTY_VOUCHER','DUPLICATE_VOUCHER')),
    reason TEXT NOT NULL CHECK(length(reason)>0),
    evidence TEXT NOT NULL CHECK(json_valid(evidence) AND json_type(evidence)='object'),
    PRIMARY KEY(review_id,claim_id,issue_type)
) STRICT;
"""

ACCESS_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
    account_id TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('EMPLOYEE','FINANCE')),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1))
) STRICT;
CREATE TABLE IF NOT EXISTS finance_scope(
    finance_id TEXT NOT NULL REFERENCES accounts(account_id),
    owner TEXT NOT NULL REFERENCES users(user_id),
    PRIMARY KEY(finance_id,owner)
) STRICT;
CREATE TABLE IF NOT EXISTS review_actions(
    review_id TEXT PRIMARY KEY REFERENCES reviews(review_id),
    reviewer_id TEXT NOT NULL REFERENCES accounts(account_id),
    decision TEXT NOT NULL CHECK(decision IN ('REVIEWED','RETURNED')),
    comment TEXT NOT NULL CHECK(length(comment)<=500 AND
        (decision!='RETURNED' OR length(trim(comment))>0)),
    reviewed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
) STRICT;
CREATE INDEX IF NOT EXISTS reviews_owner_time ON reviews(owner, created_at DESC, review_id DESC);
"""

SAMPLES = [
    ("BX101", "U1", "B001", "V01", 12500, 1),
    ("BX102", "U1", "B001", "V02", 8000, 0),
    ("BX103", "U1", "B001", "V03", 3000, 1),
    ("BX104", "U1", "B001", " v03 ", 4500, 1),
    ("BX105", "U1", "B002", None, 1000, 0),
    ("BX106", "U1", "B002", "  ", 1200, 1),
    ("BX107", "U1", "B002", "V01", 1500, 1),
    ("BX201", "U2", "B001", "V01", 1234, 1),
    ("BX202", "U2", "B900", "V09", 5678, 0),
]


@contextmanager
def connection(path: Path, mode="ro", *, timeout=2):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode,
                                 uri=True, timeout=timeout, autocommit=True)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        yield db


class CommitUnknown(Exception):
    """COMMIT 报错且连接已不在事务中，不能据此推断是否持久化。"""


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        try:
            db.execute("COMMIT")
        except sqlite3.Error as exc:
            if not db.in_transaction:
                raise CommitUnknown from exc
            raise
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")


BACKOFF = (0.02, 0.04, 0.08, 0.12)
LOCK_BUDGET = 1.0


class WriteBusy(Exception):
    def __init__(self, attempts):
        self.attempts = attempts

    def result(self):
        return dict(ok=False, code="DB_UNAVAILABLE", reason="DB_BUSY",
                    attempts=self.attempts, message="数据库写入繁忙，请稍后再试")


def run_write(path, action):
    """只在进入业务事务前重试 SQLITE_BUSY。退出连接后才退避。"""
    deadline = monotonic() + LOCK_BUDGET
    for attempt in range(1, len(BACKOFF) + 2):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise WriteBusy(attempt - 1)
        started = False
        try:
            with connection(path, "rw", timeout=min(0.12, remaining)) as db, transaction(db):
                started = True
                return action(db)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xff != sqlite3.SQLITE_BUSY:
                raise
            if started or attempt > len(BACKOFF):
                raise WriteBusy(attempt) from exc
        sleep(min(BACKOFF[attempt - 1], max(0, deadline - monotonic())))


def seed(db):
    db.executemany("INSERT INTO users VALUES (?,?)", [("U1", "模拟甲"), ("U2", "模拟乙")])
    db.executemany("INSERT INTO batches VALUES (?,?)",
                   [("U1", "B001"), ("U1", "B002"), ("U1", "B003"),
                    ("U2", "B001"), ("U2", "B900")])
    db.executemany("""INSERT INTO claims
        (claim_id,owner,batch_id,voucher,amount_cents,materials_complete)
        VALUES (?,?,?,?,?,?)""", SAMPLES)


def _legacy_reviews(db):
    columns = db.execute("PRAGMA table_xinfo(reviews)").fetchall()
    return bool(columns) and "version" not in {row[1] for row in columns}


def _migrate(db):
    # SQLite 重命名父表时同步更新旧明细的外键。先复制父表，最后先删旧子表。
    legacy = _legacy_reviews(db)
    if legacy:
        indexes = db.execute("""
            SELECT sql FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL
            AND tbl_name IN ('reviews','review_issues')
        """).fetchall()
        db.execute("ALTER TABLE reviews RENAME TO reviews_old")
        db.execute("ALTER TABLE review_issues RENAME TO review_issues_old")
    for statement in (SCHEMA + REVIEW_SCHEMA).split(";"):
        if statement.strip():
            db.execute(statement)
    if legacy:
        db.execute("""INSERT INTO reviews
            SELECT review_id,owner,batch_id,snapshot_hash,rule_version,status,
                   checked,issue_count,created_at,first_request_id FROM reviews_old""")
        db.execute("""INSERT INTO review_issues
            SELECT review_id,claim_id,issue_type,reason,evidence FROM review_issues_old""")
        db.execute("DROP TABLE review_issues_old")
        db.execute("DROP TABLE reviews_old")
        for ddl, in indexes:
            db.execute(ddl)
    for statement in ACCESS_SCHEMA.split(";"):
        if statement.strip():
            db.execute(statement)
    if db.execute("PRAGMA foreign_key_check").fetchone() or db.execute(
            "PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise sqlite3.IntegrityError("数据库升级校验失败")


def initialize(path: Path = DB):
    path.parent.mkdir(parents=True, exist_ok=True)
    with connection(path, "rwc") as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if "claims" in tables and ("reviews" not in tables or _legacy_reviews(db)):
            backup = path.with_name(f"{path.name}.{uuid4().hex}.bak.sqlite3")
            with connection(backup, "rwc") as dest:
                db.backup(dest)
        with transaction(db):
            fresh = not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table'").fetchone()
            _migrate(db)
            if fresh:
                seed(db)


if __name__ == "__main__":
    initialize()
    with connection(DB) as db:
        print("users, batches, claims", db.execute(
            "SELECT (SELECT count(*) FROM users),(SELECT count(*) FROM batches),count(*) FROM claims"
        ).fetchone())
