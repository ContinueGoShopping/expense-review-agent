"""并发与版本。所有写入都使用每例独立的 SQLite 文件。"""
import asyncio
import json
import multiprocessing
import os
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager
from functools import partial

import pytest

from app import database, reviews
from app.materials import update_claim
from scripts import review_host


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "并发 测试.sqlite3"
    database.initialize(path)
    return path


def grant(path, owner="U1", batch="B001"):
    report = reviews.preview(path, owner, batch)
    return review_host.confirm(owner, report, lambda _: f"确认提交 {batch}")


def submit(path, auth):
    return reviews.create_review(path, auth.owner, auth.batch_id, auth)


def edit(path, amount, version=1):
    return update_claim(path, "U1", "B001", "BX101", version, {"amount_cents": amount})


def verify(path, records=(), versions=None):
    """关掉写连接后，独立校验每个业务键、编号、明细和所有申请版本。"""
    expected = {(a.owner, a.batch_id, a.snapshot_hash, a.rule_version):
                (reply["review_id"], len(reply["issues"])) for a, reply in records}
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)) as con:
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        rows = con.execute("""
            SELECT owner,batch_id,snapshot_hash,rule_version,review_id,issue_count FROM reviews
        """).fetchall()
        assert len(rows) == len(expected)
        assert {row[:4]: row[4:] for row in rows} == expected
        actual = dict(con.execute("SELECT review_id,count(*) FROM review_issues GROUP BY review_id"))
        assert actual == dict(expected.values())
        assert dict(con.execute("SELECT claim_id,version FROM claims")) == {
            row[0]: (versions or {}).get(row[0], 1) for row in database.SAMPLES}
        return len(rows), sum(actual.values())


def race(*jobs):
    barrier = threading.Barrier(len(jobs), timeout=10)

    def start(job):
        barrier.wait()
        return job()

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [pool.submit(start, job) for job in jobs]
        return [f.result(timeout=15) for f in futures]


def one_review(db, auth, replies):
    codes = Counter(r["code"] for r in replies)
    assert codes == {"CREATED": 1, "EXISTING": len(replies)-1}
    assert len({r["review_id"] for r in replies}) == 1
    assert all((r["checked"], r["issue_count"]) == (4, 3) for r in replies)
    assert verify(db, [(auth, replies[0])]) == (1, 3)
    print(dict(codes), "SQL 1/3")


class TestCompetition:
    @pytest.mark.parametrize("case", ["A_sequence", "B_same_request", "C_distinct_requests"])
    def test_same_object(self, db, case):
        auth = grant(db)
        if case == "A_sequence":
            replies = [submit(db, auth) for _ in range(10)]
        else:
            grants = [auth]*10 if case == "B_same_request" else [grant(db) for _ in range(10)]
            assert len({a.request_id for a in grants}) == (1 if case == "B_same_request" else 10)
            replies = race(*(partial(submit, db, a) for a in grants))
        print(case, end=" ")
        one_review(db, auth, replies)

    @pytest.mark.parametrize("case", ["D_batches", "E_users"])
    def test_distinct(self, db, case):
        other = grant(db, "U1", "B002") if case == "D_batches" else grant(db, "U2", "B900")
        auth = grant(db)
        replies = race(partial(submit, db, auth), partial(submit, db, other))
        assert [r["code"] for r in replies] == ["CREATED", "CREATED"]
        assert replies[0]["review_id"] != replies[1]["review_id"]
        counts = verify(db, zip([auth, other], replies))
        assert counts == ((2, 6) if case == "D_batches" else (2, 4))
        print(case, "SQL", counts)

    def test_version_race(self, db):
        amounts = (12501, 12502)
        replies = race(*(partial(edit, db, amount) for amount in amounts))
        assert sorted(r["code"] for r in replies) == ["UPDATED", "VERSION_CONFLICT"]
        winner = next(a for a, r in zip(amounts, replies) if r["ok"])
        with database.connection(db) as con:
            assert con.execute("SELECT amount_cents FROM claims WHERE claim_id='BX101'").fetchone() == (winner,)
        assert verify(db, versions={"BX101": 2}) == (0, 0)
        print("F 1 updated, 1 conflict, version 2")

    def test_review_race(self, db):
        auth = grant(db)
        reply, change = race(partial(submit, db, auth), partial(edit, db, 12501))
        assert change == dict(ok=True, code="UPDATED", version=2)
        assert reply["code"] in {"CREATED", "MATERIAL_CHANGED"}
        assert grant(db).snapshot_hash != auth.snapshot_hash
        records = [(auth, reply)] if reply["created"] else []
        counts = verify(db, records, {"BX101": 2})
        assert counts == ((1, 3) if reply["code"] == "CREATED" else (0, 0))
        print("G", reply["code"], "SQL", counts)

    def test_processes(self, db):
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2, timeout=20)
        auth = grant(db)
        workers = []
        try:
            for _ in range(2):
                reader, writer = ctx.Pipe(duplex=False)
                proc = ctx.Process(target=process_submit, args=(db, auth, barrier, writer))
                proc.start()
                writer.close()
                workers.append((proc, reader))
            replies = []
            for proc, reader in workers:
                assert reader.poll(30)
                pid, reply = reader.recv()
                assert pid == proc.pid
                replies.append(reply)
                proc.join(10)
                assert proc.exitcode == 0
            assert len({p.pid for p, _ in workers}) == 2
        finally:
            for proc, reader in workers:
                reader.close()
                if proc.is_alive():
                    proc.terminate()
                    proc.join(5)
        print("H spawn", end=" ")
        one_review(db, auth, replies)


def process_submit(path, auth, barrier, writer):
    with writer:
        barrier.wait()
        writer.send((os.getpid(), submit(path, auth)))


def test_patch(db):
    change = partial(update_claim, db, "U1", "B001", "BX101")
    fields = dict(amount_cents=6500, voucher=None, materials_complete=False)
    assert change(1, fields) == dict(ok=True, code="UPDATED", version=2)
    assert change(1, fields)["code"] == "VERSION_CONFLICT"
    assert change(2, fields) == dict(ok=True, code="UNCHANGED", version=2)
    assert change(1, {"voucher": "other"})["code"] == "VERSION_CONFLICT"
    assert reviews.preview(db, "U1", "B001")["claims"][0] == dict(claim_id="BX101", version=2, **fields)
    verify(db, versions={"BX101": 2})


def test_validation(db):
    for patch in [{}, {"version": 3}, {"owner": "U2"}, {"materials_complete": 1},
                  {"materials_complete": None}, {"voucher": 3}, {"voucher": "V"*129},
                  {"user_id": "U2", "voucher": "V"}]:
        assert update_claim(db, "U1", "B001", "BX101", 1, patch)["code"] == "INVALID_ARGUMENT"
    for bad in [0, -1, True, "100", 1.5, None, 2**63]:
        assert edit(db, bad)["code"] == "INVALID_ARGUMENT"
        assert edit(db, 1, bad)["code"] == "INVALID_ARGUMENT"
    for owner, batch, claim in [("U1", "B001", "BX201"), ("U1", "B002", "BX101"),
                                ("U1", "B001", "BX999"), ("U2", "B001", "BX101")]:
        assert update_claim(db, owner, batch, claim, 1, {"amount_cents": 1}) == dict(ok=False, code="NOT_FOUND")
    verify(db)


@pytest.mark.parametrize("field,new,original", [
    ("amount_cents", 12501, 12500), ("voucher", " v01 ", "V01"), ("materials_complete", False, True),
])
def test_aba(db, field, new, original):
    auth = grant(db)
    first = submit(db, auth)
    for version, value in [(1, new), (2, original)]:
        updated = update_claim(db, "U1", "B001", "BX101", version, {field: value})
        assert updated["version"] == version + 1
        assert submit(db, auth)["code"] == "MATERIAL_CHANGED"
    second = grant(db)
    assert auth.snapshot_hash != second.snapshot_hash
    assert verify(db, [(auth, first), (second, submit(db, second))], {"BX101": 3}) == (2, 6)


def test_same_batch_isolated(db):
    auth = grant(db)
    assert update_claim(db, "U2", "B001", "BX201", 1, {"materials_complete": False})["ok"]
    assert auth.snapshot_hash == grant(db).snapshot_hash
    other = grant(db, "U2")
    records = [(a, submit(db, a)) for a in (auth, other)]
    assert verify(db, records, {"BX201": 2}) == (2, 4)


@pytest.mark.parametrize("during_wait", ["release", "expire", "change"])
def test_lock_release(db, monkeypatch, during_wait):
    auth = grant(db)
    waiting, released = threading.Event(), threading.Event()

    def backoff(delay):
        waiting.set()
        assert released.wait(5)

    monkeypatch.setattr(database, "sleep", backoff)
    with ThreadPoolExecutor(max_workers=1) as pool, database.connection(db, "rw") as holder:
        holder.execute("BEGIN IMMEDIATE")
        future = pool.submit(submit, db, auth)
        try:
            assert waiting.wait(5)
            if during_wait == "expire":
                # 确认确实遇到 SQLITE_BUSY 后才推进授权时钟。
                monkeypatch.setattr(reviews, "time", lambda: auth.expires_at + 1)
            if during_wait == "change":
                holder.execute("UPDATE claims SET version=version+1 WHERE claim_id='BX101'")
            holder.execute("COMMIT")
        finally:
            released.set()
        reply = future.result(timeout=5)
    assert reply["code"] == {"release": "CREATED", "expire": "EXPIRED",
                             "change": "MATERIAL_CHANGED"}[during_wait]
    verify(db, [(auth, reply)] if reply["created"] else [],
           {"BX101": 2} if during_wait == "change" else {})


def test_lock_exhausted(db):
    auth = grant(db)
    with database.connection(db, "rw") as holder:
        holder.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        reply = submit(db, auth)
        elapsed = time.monotonic() - start
        assert reply["code"] == "DB_UNAVAILABLE" and reply["reason"] == "DB_BUSY"
        assert 1 < reply["attempts"] <= len(database.BACKOFF)+1
        assert elapsed < database.LOCK_BUDGET + 0.5
        print("lock exhausted", reply["attempts"], round(elapsed, 3))
        holder.execute("ROLLBACK")
    assert verify(db) == (0, 0)
    assert verify(db, [(auth, submit(db, auth))]) == (1, 3)


def test_commit_busy_not_replayed(db):
    auth = grant(db)
    with database.connection(db) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM reviews").fetchone()
        reply = submit(db, auth)
        assert reply["reason"] == "DB_BUSY" and reply["attempts"] == 1
        reader.execute("ROLLBACK")
    assert verify(db) == (0, 0)
    assert verify(db, [(auth, submit(db, auth))]) == (1, 3)


def test_non_busy_errors(db, monkeypatch):
    auth = grant(db)
    opened = []
    original = database.connection

    @contextmanager
    def tracked(*args, **kwargs):
        opened.append(args[0])
        with original(*args, **kwargs) as con:
            yield con

    monkeypatch.setattr(database, "connection", tracked)
    assert submit(db.with_name("absent.sqlite3"), auth)["code"] == "DB_UNAVAILABLE"
    assert len(opened) == 1
    with original(db, "rw") as con:
        con.execute("""CREATE TRIGGER stop BEFORE INSERT ON review_issues
            WHEN (SELECT count(*) FROM review_issues)=1
            BEGIN SELECT RAISE(ABORT,'abort partial insert'); END""")
    assert submit(db, auth)["code"] == "INTERNAL_ERROR"
    assert len(opened) == 2 and verify(db) == (0, 0)
    assert reviews.recover_review(db, "U1", auth)["code"] == "NOT_FOUND"
    assert edit(db, 1, 2)["code"] == "VERSION_CONFLICT"
    assert len(opened) == 3
    assert reviews.create_review(db, "U2", "B001", auth)["code"] == "SCOPE_MISMATCH"
    assert edit(db, -1)["code"] == "INVALID_ARGUMENT"
    assert len(opened) == 3


def test_commit_uncertain(db, monkeypatch):
    auth = grant(db)
    commits = []
    original = sqlite3.connect

    class InterruptAfterCommit(sqlite3.Connection):
        def execute(self, command, *args):
            cursor = super().execute(command, *args)
            if command == "COMMIT":
                commits.append(command)
                raise sqlite3.OperationalError("outcome unknown")
            return cursor

    def connect(*args, **kwargs):
        return original(*args, **kwargs, factory=InterruptAfterCommit)

    monkeypatch.setattr(sqlite3, "connect", connect)
    restored = submit(db, auth)
    assert restored["code"] == "FOUND" and commits == ["COMMIT"]
    assert verify(db, [(auth, restored)]) == (1, 3)


def test_response_lost(db, monkeypatch):
    auth = grant(db)
    async def lose_reply(client, tool, **args):
        await asyncio.wait_for(client.call_tool(tool, args), 10)
        # 丢弃真实 MCP 响应，宿主只能使用发送前保存的业务键。
        raise ConnectionError("response lost")

    monkeypatch.setattr(review_host, "call", lose_reply)
    restored = asyncio.run(review_host.submit_confirmed(db, "U1", auth))
    assert restored["code"] == "FOUND"
    assert verify(db, [(auth, restored)]) == (1, 3)
    receipt = review_host.receipt_path(db, "U1", auth.request_id)
    assert set(json.loads(receipt.read_bytes())) == {"owner", "batch_id", "snapshot_hash", "rule_version"}
    key = reviews.ReviewKey.model_validate_json(receipt.read_bytes())
    assert reviews.create_review(db, "U1", "B001", key)["code"] == "UNCONFIRMED"
    assert reviews.recover_review(db, "U2", key)["code"] == "NOT_FOUND"
    assert review_host.recover(db, "U2", auth.request_id)["code"] == "NOT_FOUND"
    mismatch = grant(db, batch="B002").model_copy(update={"request_id": auth.request_id})
    assert asyncio.run(review_host.submit_confirmed(db, "U1", mismatch))["code"] == "SCOPE_MISMATCH"

    retry = grant(db)
    assert retry.request_id != auth.request_id
    again = asyncio.run(review_host.submit_confirmed(db, "U1", retry))
    assert again == restored
    with database.connection(db) as con:
        assert con.execute("SELECT first_request_id FROM reviews").fetchall() == [(auth.request_id,)]
    assert submit(db, retry)["code"] == "EXISTING"
    assert update_claim(db, "U1", "B001", "BX104", 1, {"voucher": "NEW"})["ok"]
    current = grant(db)
    new = submit(db, current)
    assert new["issue_count"] == 1 and new["review_id"] != restored["review_id"]
    monkeypatch.setattr(reviews, "time", lambda: retry.expires_at + 1)
    assert submit(db, retry)["code"] == "EXPIRED"
    monkeypatch.setattr(reviews, "RULE_VERSION", "claims-v2")
    for request in [auth, retry]:
        assert review_host.recover(db, "U1", request.request_id) == restored
    assert verify(db, [(auth, restored), (current, new)], {"BX104": 2}) == (2, 4)


def test_not_sent_and_unknown(db, monkeypatch):
    auth = grant(db)

    @asynccontextmanager
    async def disconnected(*args):
        raise ConnectionError("before dispatch")
        yield

    with monkeypatch.context() as temporary:
        temporary.setattr(review_host, "session", disconnected)
        assert asyncio.run(review_host.submit_confirmed(db, "U1", auth))["code"] == "NOT_SENT"

    async def interrupted(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(review_host, "call", interrupted)
    assert asyncio.run(review_host.submit_confirmed(db, "U1", auth))["code"] == "UNKNOWN"
    assert review_host.recover(db, "U1", auth.request_id)["code"] == "NOT_FOUND"
    assert verify(db) == (0, 0)
