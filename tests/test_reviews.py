import asyncio
import json
import sqlite3
from contextlib import closing
from time import time
from uuid import uuid4

import pytest

from app import reviews as r
from app.database import SCHEMA, connection, initialize, seed
from app.tools import claims
from scripts import review_host


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "隔离 模拟.sqlite3"
    initialize(path)
    return path


def sql(path, query, args=()):
    with closing(sqlite3.connect(path, timeout=0, autocommit=True)) as con:
        con.execute("PRAGMA foreign_keys=ON")
        return con.execute(query, args).fetchall()


def state(path):
    return sql(path, "SELECT (SELECT count(*) FROM reviews),count(*) FROM review_issues")[0]


def grant(path, owner="U1", batch="B001"):
    with connection(path) as con:
        digest = r.snapshot(owner, claims.read_batch(con, owner, batch))
    return r.Grant(owner=owner, batch_id=batch, snapshot_hash=digest, rule_version=r.RULE_VERSION,
                   expires_at=time()+60, request_id=uuid4().hex)


def submit(path, owner="U1", batch="B001"):
    return r.create_review(path, owner, batch, grant(path, owner, batch))


def test_upgrade(tmp_path):
    path = tmp_path / "old.sqlite3"
    with connection(path, "rwc") as con:
        con.executescript(SCHEMA)
        seed(con)
        con.execute("DELETE FROM claims WHERE claim_id='BX101'")
        con.execute("UPDATE users SET name='已修改' WHERE user_id='U1'")

    def dump(file):
        return [sql(file, q) for q in ("SELECT * FROM users", "SELECT * FROM batches", "SELECT * FROM claims")]

    original = dump(path)
    initialize(path)
    assert dump(path) == original == dump(next(tmp_path.glob("*.bak.sqlite3")))
    assert submit(path)["checked"] == 3
    initialize(path)
    assert dump(path) == original and state(path) == (1, 3)
    assert sql(path, "PRAGMA foreign_key_check") == []


def test_constraints(db):
    assert sql(db, """SELECT (SELECT count(*) FROM users),
               (SELECT count(*) FROM batches),count(*) FROM claims""") == [(2, 5, 9)]
    assert state(db) == (0, 0)
    submit(db)
    with connection(db, "rw") as con:
        assert con.execute("PRAGMA foreign_keys").fetchone() == (1,)
        for statement, error in [
            ("UPDATE reviews SET batch_id='B900'", "FOREIGN KEY"),
            ("UPDATE review_issues SET review_id='other'", "FOREIGN KEY"),
            ("UPDATE reviews SET status='PAID'", "CHECK"),
            ("UPDATE review_issues SET evidence='[]'", "CHECK"),
            ("INSERT INTO review_issues SELECT * FROM review_issues", "UNIQUE"),
            ("""INSERT INTO reviews SELECT 'Rother',owner,batch_id,snapshot_hash,
                rule_version,status,checked,issue_count,created_at,first_request_id FROM reviews""",
             "UNIQUE constraint failed: reviews.owner"),
        ]:
            with pytest.raises(sqlite3.IntegrityError, match=error):
                con.execute(statement)
    assert state(db) == (1, 3)


def test_snapshot(db):
    with connection(db) as con:
        batch = claims.read_batch(con, "U1", "B001")
    initial = r.snapshot("U1", batch)
    assert initial == grant(db).snapshot_hash
    batch["claims"].reverse()
    assert initial == r.snapshot("U1", batch)
    sql(db, "UPDATE claims SET voucher=NULL WHERE owner='U2'")
    assert initial == grant(db).snapshot_hash


@pytest.mark.parametrize("change", [
    "UPDATE claims SET amount_cents=1 WHERE claim_id='BX101'",
    "UPDATE claims SET materials_complete=0 WHERE claim_id='BX101'",
    "UPDATE claims SET voucher=' v01 ' WHERE claim_id='BX101'",
    "UPDATE claims SET version=2 WHERE claim_id='BX101'",
    "DELETE FROM claims WHERE claim_id='BX101'",
    "INSERT INTO claims VALUES ('BX111','U1','B001',NULL,1,1,1)",
])
def test_material_change(db, change):
    old = grant(db)
    sql(db, change)
    assert old.snapshot_hash != grant(db).snapshot_hash
    assert r.create_review(db, "U1", "B001", old)["code"] == "MATERIAL_CHANGED"
    assert state(db) == (0, 0)
    assert submit(db)["created"]


def test_history(db, monkeypatch):
    first = submit(db)
    old = grant(db)
    sql(db, "UPDATE claims SET voucher='V05' WHERE claim_id='BX104'")
    second = submit(db)
    assert second["issue_count"] == 1
    current = grant(db)
    monkeypatch.setattr(r, "RULE_VERSION", "claims-v2")
    assert r.create_review(db, "U1", "B001", current)["code"] == "RULE_CHANGED"
    assert state(db) == (2, 4)
    third = submit(db)
    assert len({x["review_id"] for x in [first, second, third]}) == 3
    assert state(db) == (3, 5)
    assert sql(db, "SELECT snapshot_hash,rule_version FROM reviews WHERE review_id=?",
               (first["review_id"],)) == [(old.snapshot_hash, "claims-v1")]
    assert r.get_review_status(db, "U1", first["review_id"])["issues"] == first["issues"]


def test_persist(db):
    for batch, checked in [("B001", 4), ("B002", 3)]:
        report = claims.check_claims(db, "U1", batch)
        created = submit(db, batch=batch)
        assert created["created"] and created["status"] == "PENDING_REVIEW"
        rid = created["review_id"]
        assert sql(db, "SELECT checked,issue_count FROM reviews WHERE review_id=?", (rid,)) == [(checked, 3)]
        saved = sql(db, """SELECT claim_id,issue_type,reason,evidence FROM review_issues
                        WHERE review_id=? ORDER BY claim_id,issue_type""", (rid,))
        expected = sorted(report["issues"], key=lambda i: (i["claim_id"], i["type"]))
        assert [dict(claim_id=k, type=t, reason=m, evidence=json.loads(e))
                for k, t, m, e in saved] == expected == created["issues"]
        status = r.get_review_status(db, "U1", rid)
        assert status["status"] == "PENDING_REVIEW" and status["issues"] == expected
    assert state(db) == (2, 6)


@pytest.mark.parametrize("owner,batch,code", [
    ("U1", "B003", "EMPTY_BATCH"), ("U2", "B001", "NO_ISSUES"),
    ("U1", "B900", "NOT_FOUND"), ("U1", "B999", "NOT_FOUND"),
])
def test_skipped(db, owner, batch, code):
    assert submit(db, owner, batch)["code"] == code
    assert state(db) == (0, 0)


def test_retry(db):
    auth = grant(db)
    first = r.create_review(db, "U1", "B001", auth)
    saved = sql(db, "SELECT rowid,* FROM review_issues")
    assert first["code"] == "CREATED"
    sql(db, "UPDATE reviews SET status='REVIEWED'")
    for retry in (auth, grant(db)):
        other = r.create_review(db, "U1", "B001", retry)
        assert other["code"] == "EXISTING" and not other["created"]
        assert other["review_id"] == first["review_id"] and other["status"] == "REVIEWED"
        assert sql(db, "SELECT first_request_id FROM reviews") == [(auth.request_id,)]
        assert state(db) == (1, 3) and sql(db, "SELECT rowid,* FROM review_issues") == saved


def test_ownership(db):
    sql(db, "UPDATE claims SET materials_complete=0 WHERE owner='U2'")
    mine = submit(db)
    theirs = submit(db, "U2")
    assert state(db) == (2, 4) and mine["review_id"] != theirs["review_id"]
    assert r.get_review_status(db, "U1", theirs["review_id"]) == r.get_review_status(
        db, "U1", "R"+"0"*32) == r.result("NOT_FOUND")


def test_scope(db):
    auth = grant(db)
    assert r.create_review(db, "U1", "B001")["code"] == "UNCONFIRMED"
    assert r.create_review(db, "U2", "B001", auth)["code"] == "SCOPE_MISMATCH"
    assert r.create_review(db, "U1", "B002", auth)["code"] == "SCOPE_MISMATCH"
    expired = auth.model_copy(update={"expires_at": time()-1})
    assert r.create_review(db, "U1", "B001", expired)["code"] == "EXPIRED"
    assert r.create_review(db, "U1", "B001' OR 1=1", auth)["code"] == "INVALID_ARGUMENT"
    assert r.get_review_status(db, "U1", "R' OR 1=1")["code"] == "INVALID_ARGUMENT"
    assert state(db) == (0, 0)


@pytest.mark.parametrize("fail_at", [0, 1])
def test_rollback(db, fail_at):
    other = submit(db, batch="B002")
    saved = sql(db, "SELECT * FROM review_issues")
    sql(db, f"""CREATE TRIGGER fail BEFORE INSERT ON review_issues
        WHEN (SELECT count(*) FROM review_issues WHERE review_id=NEW.review_id)={fail_at}
        BEGIN SELECT RAISE(ABORT,'private failure'); END""")
    assert submit(db) == r.result("INTERNAL_ERROR", batch_id="B001")
    assert state(db) == (1, 3)
    assert sql(db, "SELECT review_id FROM reviews") == [(other["review_id"],)]
    assert sql(db, "SELECT * FROM review_issues") == saved
    sql(db, "DROP TRIGGER fail")
    assert submit(db)["created"] and state(db) == (2, 6)


def test_unavailable(db):
    missing = db.with_name("missing.sqlite3")
    auth = grant(db)
    assert r.create_review(missing, "U1", "B001", auth)["code"] == "DB_UNAVAILABLE"
    assert not missing.exists()
    with connection(db, "rw") as con:
        con.execute("BEGIN IMMEDIATE")
        assert r.create_review(db, "U1", "B001", auth)["code"] == "DB_UNAVAILABLE"
        con.execute("ROLLBACK")
    assert state(db) == (0, 0)
    assert submit(db)["created"]


@pytest.mark.parametrize("answer", ["", "取消", "确认提交 B002", "确认提交 B001 ", None])
def test_cancel(db, answer):
    def ask(_):
        if answer is None:
            raise TimeoutError
        return answer

    assert review_host.confirm("U1", r.preview(db, "U1", "B001"), ask) is None
    assert state(db) == (0, 0)


def test_host(db):
    asyncio.run(review_host.demo(db, ask=lambda _: "取消"))
    assert state(db) == (0, 0)
    status = asyncio.run(review_host.demo(db, ask=lambda _: "确认提交 B001"))
    assert status["status"] == "PENDING_REVIEW" and state(db) == (1, 3)
    assert review_host.counts(db, "U2") == (0, 0)


def test_host_stale(db):
    def change_after_preview(_):
        sql(db, "UPDATE claims SET version=2 WHERE claim_id='BX102'")
        return "确认提交 B001"

    reply = asyncio.run(review_host.demo(db, ask=change_after_preview))
    assert reply["code"] == "MATERIAL_CHANGED" and state(db) == (0, 0)


def test_redirected_input(db, monkeypatch):
    from io import StringIO

    monkeypatch.setattr("sys.stdin", StringIO("确认提交 B001\n"))
    assert review_host.terminal("test") == ""
    assert state(db) == (0, 0)


async def protocol(db):
    async with review_host.session(db, "U1") as client:
        tools = (await client.list_tools()).tools
        for tool in tools:
            status = tool.name == "get_review_status"
            key = "review_id" if status else "batch_id"
            schema = tool.inputSchema
            assert schema["additionalProperties"] is False
            assert schema["required"] == list(schema["properties"]) == [key]
            assert schema["properties"][key]["pattern"] == (r"^R[0-9a-f]{32}$" if status else r"^B[0-9]{3}$")
            for bad in [{}, {key: 42}, {key: "B001' OR 1=1"}, {key: "bad"}, {key: "B001", "user_id": "U2"}]:
                assert (await client.call_tool(tool.name, bad)).isError
        denied = await review_host.call(client, "create_review", batch_id="B001")
        assert denied["code"] == "UNCONFIRMED"
        forged = await client.call_tool("create_review", {"batch_id": "B001", "confirmed": True})
        assert forged.isError and state(db) == (0, 0)
        assert not (await review_host.call(client, "list_claims", batch_id="B900"))["found"]
        report = await review_host.call(client, "check_claims", batch_id="B001")
        assert report["checked"] == 4 and report["issue_count"] == 3
        auth = review_host.confirm("U1", report, lambda _: "确认提交 B001")
        async with review_host.session(db, "U1", auth) as writer:
            for key in ("user_id", "owner", "role", "approved", "confirmed", "issues",
                        "rule_version", "reviewer", "is_admin", "grant", "path", "status"):
                reply = await writer.call_tool("create_review", {"batch_id": "B001", key: True})
                assert reply.isError and "INVALID_ARGUMENT" in reply.content[0].text
            assert (await review_host.call(writer, "create_review", batch_id="B002"))["code"] == "SCOPE_MISMATCH"
            assert state(db) == (0, 0)
            first = await review_host.call(writer, "create_review", batch_id="B001")
            second = await review_host.call(writer, "create_review", batch_id="B001")
            assert first["created"] and second["code"] == "EXISTING"
            assert first["review_id"] == second["review_id"]
        status = await review_host.call(client, "get_review_status", review_id=first["review_id"])
        assert status["status"] == "PENDING_REVIEW"
        assert state(db) == (1, 3)
        events = [json.loads(line) for line in (db.parent / "server.jsonl").read_text("utf8").splitlines()]
        traces = {e["trace"] for e in events}
        assert len(events) == len(traces)
        assert all(x["trace"] in traces for x in [denied, report, first, second, status])
        assert [e["request_id"] for e in events if "request_id" in e] == [auth.request_id]*3
    async with review_host.session(db, "U2") as other:
        private = await review_host.call(other, "get_review_status", review_id=first["review_id"])
        missing = await review_host.call(other, "get_review_status", review_id="R"+"0"*32)
        assert private.pop("trace") != missing.pop("trace")
        assert private == missing == r.result("NOT_FOUND")


def test_review_stdio(db, monkeypatch):
    monkeypatch.setenv("ZHIPU_API_KEY", "test-canary")
    asyncio.run(protocol(db))
