"""HTTP、SQLite 与真实 stdio 的隔离集成测试。只使用运行时生成的测试凭据。"""
import asyncio
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from app import auth, database, reviews, workflow
from app.main import PREFIX, create_app
from scripts import review_host, service_setup

LOGIN = PREFIX+"/auth/login"
ME = PREFIX+"/auth/me"
CLAIMS = PREFIX+"/claims"
REVIEWS = PREFIX+"/reviews"


@pytest.fixture(scope="module")
def provisioned(tmp_path_factory):
    path = tmp_path_factory.mktemp("users") / "base.sqlite3"
    database.initialize(path)
    passwords = {name: secrets.token_urlsafe(24) for name in auth.DEMO_ROLES}
    auth.provision(path, passwords)
    return path, passwords


@pytest.fixture
def db(tmp_path, provisioned):
    path = tmp_path / "独立 库.sqlite3"
    with database.connection(provisioned[0]) as source, database.connection(path, "rwc") as target:
        source.backup(target)
    service_setup.prepare(path)
    yield path
    assert sql(path, "PRAGMA foreign_key_check") == []
    assert sql(path, "PRAGMA integrity_check") == [("ok",)]


@pytest.fixture
def api(db):
    with TestClient(create_app(db)) as client:
        yield client


def sql(path, query, args=()):
    with database.connection(path, "rw") as con:
        return con.execute(query, args).fetchall()


def login(client, provisioned, who):
    response = client.post(LOGIN, data={"username": who, "password": provisioned[1][who],
                                        "grant_type": "password", "scope": ""})
    assert response.status_code == 200
    assert response.json()["token_type"] == "bearer"
    return {"Authorization": "Bearer " + response.json()["access_token"]}


@pytest.fixture
def headers(api, provisioned):
    return {user: login(api, provisioned, user) for user in auth.DEMO_ROLES}


def submit(db, owner="U1", batch="B001"):
    report = reviews.preview(db, owner, batch)
    grant = review_host.confirm(owner, report, lambda _: f"确认提交 {batch}")
    result = reviews.create_review(db, owner, batch, grant)
    assert result["ok"]
    return result["review_id"]


def check(response, status, code):
    assert response.status_code == status
    assert set(response.json()) == {"code", "message"} and response.json()["code"] == code


def final(db, rid):
    return sql(db, """SELECT r.status,r.version,a.reviewer_id,a.decision,a.comment,a.reviewed_at
                      FROM reviews r LEFT JOIN review_actions a USING(review_id)
                      WHERE review_id=?""", (rid,))


def test_keys_and_setup(tmp_path, monkeypatch):
    path = tmp_path/"init.sqlite3"
    with pytest.raises(RuntimeError):
        create_app(path)
    with pytest.raises(RuntimeError):
        create_app(path, b"")
    service_setup.prepare(path)
    first = (tmp_path/"jwt.key").read_bytes()
    password = secrets.token_urlsafe(24)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(service_setup, "getpass", lambda prompt: password)
    service_setup.accounts(path)
    hashes = sql(path, "SELECT password_hash FROM accounts")
    assert len(set(hashes)) == 4 and all(h.startswith("$argon2id$") and password not in h for h, in hashes)
    sql(path, "DELETE FROM finance_scope WHERE finance_id='F1'")
    service_setup.prepare(path)
    service_setup.accounts(path)
    assert sql(path, "SELECT password_hash FROM accounts") == hashes
    assert sql(path, "SELECT * FROM finance_scope") == [("F2", "U2")]
    assert (tmp_path/"jwt.key").read_bytes() == first


def test_login_privacy(db, api, provisioned, caplog):
    pw = provisioned[1]["U1"]
    sql(db, "UPDATE accounts SET enabled=0 WHERE account_id='U2'")
    failures = [api.post(LOGIN, data={"username": name, "password": p}) for name, p in
                [("U1", pw+"!"), ("unknown", pw), ("U2", provisioned[1]["U2"])]]
    for res in failures:
        check(res, 401, "INVALID_LOGIN")
        assert res.json() == failures[0].json()
    invalid = api.post(LOGIN, data={"password": pw, "role": "FINANCE"})
    check(invalid, 422, "INVALID_ARGUMENT")
    assert pw not in invalid.text
    header = login(api, provisioned, "U1")
    me = api.get(ME, headers=header)
    assert me.json() == {"account_id": "U1", "role": "EMPLOYEE"}
    check(api.get(ME), 401, "INVALID_TOKEN")
    sql(db, "UPDATE accounts SET enabled=0 WHERE account_id='U1'")
    check(api.get(ME, headers=header), 401, "INVALID_TOKEN")
    for value in (pw, "$argon2id", header["Authorization"].split()[1]):
        assert value not in caplog.text+me.text+"".join(r.text for r in failures)


def test_token_validation(api, db, provisioned):
    secret = (db.parent/"jwt.key").read_bytes()
    now = int(time.time())
    claims = dict(sub="U1", iat=now, exp=now+60, iss=auth.ISSUER, aud=auth.AUDIENCE)
    valid = login(api, provisioned, "U1")["Authorization"].split()[1]
    prefix, signature = valid.rsplit(".", 1)
    bad = ["broken", prefix+"."+("A" if signature[0] != "A" else "B")+signature[1:],
           jwt.encode(claims, secrets.token_bytes(48)), jwt.encode(claims, secret, algorithm="HS384")]
    for field in claims:
        bad.append(jwt.encode({k: v for k, v in claims.items() if k != field}, secret))
    for change in [dict(iat=now-120, exp=now-60), dict(iat=now+30), dict(sub=""),
                   dict(iss="other"), dict(aud="other"), dict(sub="unknown"), dict(exp="abc")]:
        bad.append(jwt.encode({**claims, **change}, secret))
    for value in bad:
        res = api.get(ME, headers={"Authorization": "Bearer "+value})
        check(res, 401, "INVALID_TOKEN")
        assert value not in res.text


def test_scope(db, api, headers):
    mine = submit(db)
    other = submit(db, "U2", "B900")
    assert api.get(PREFIX+"/batches", headers=headers["U1"]).json() == ["B001", "B002", "B003"]
    for who in ("U1", "F1"):
        h = headers[who]
        assert [r["review_id"] for r in api.get(REVIEWS, headers=h).json()] == [mine]
        assert api.get(REVIEWS+"?offset=1", headers=h).json() == []
        assert api.get(REVIEWS+"?batch_id=B900", headers=h).json() == []
        assert all(r["owner"] == "U1" for r in api.get(CLAIMS, headers=h).json())
        assert api.get(CLAIMS+"/BX101", headers=h).json()["owner"] == "U1"
        assert api.get(REVIEWS+"/"+mine, headers=h).json()["issue_count"] == 3
        for url in (CLAIMS+"/BX201", REVIEWS+"/"+other, REVIEWS+"/R"+"0"*32):
            check(api.get(url, headers=h), 404, "NOT_FOUND")
    assert api.get(REVIEWS, headers=headers["F2"]).json()[0]["review_id"] == other
    body = dict(expected_version=1, comment="核对")
    for who, rid, code in [("F1", other, 404), ("F2", mine, 404), ("U1", mine, 403)]:
        for action in ("approve", "return"):
            check(api.post(f"{REVIEWS}/{rid}/{action}", headers=headers[who], json=body),
                  code, "FORBIDDEN" if code == 403 else "NOT_FOUND")
    assert sql(db, "SELECT * FROM review_actions") == []
    sql(db, "DELETE FROM finance_scope WHERE finance_id='F1'")
    assert api.get(REVIEWS, headers=headers["F1"]).json() == []
    check(api.get(REVIEWS+"/"+mine, headers=headers["F1"]), 404, "NOT_FOUND")
    sql(db, "UPDATE accounts SET role='EMPLOYEE' WHERE account_id='F2'")
    check(api.post(f"{REVIEWS}/{other}/approve", headers=headers["F2"], json=body), 403, "FORBIDDEN")


def test_claim_edits(db, api, headers):
    url = CLAIMS+"/BX101"
    body = dict(expected_version=1, amount_cents=12501, voucher=None, materials_complete=False)
    assert api.patch(url, headers=headers["U1"], json=body).json() == {"code":"UPDATED", "version":2}
    check(api.patch(url, headers=headers["U1"], json=body), 409, "VERSION_CONFLICT")
    check(api.patch(url, headers=headers["U2"], json=body), 404, "NOT_FOUND")
    check(api.patch(url, headers=headers["F1"], json=body), 403, "FORBIDDEN")
    for bad in [dict(owner="U2"), dict(role="FINANCE"), dict(version=30), dict(amount_cents=True),
                dict(materials_complete=0), dict(expected_version="1"), dict(amount_cents=0)]:
        check(api.patch(url, headers=headers["U1"], json={**body, **bad}), 422, "INVALID_ARGUMENT")
    assert sql(db, "SELECT amount_cents,voucher,materials_complete,version FROM claims WHERE claim_id='BX101'") == [
        (12501, None, 0, 2)]


def test_filter_and_input(db, api, headers):
    ids = [submit(db), submit(db, batch="B002")]
    h = headers["F1"]
    for query in ["limit=0", "limit=101", "offset=-1", "limit=1.0", "status=PAID", "batch_id=--", "owner=U2"]:
        check(api.get(REVIEWS+"?"+query, headers=h), 422, "INVALID_ARGUMENT")
    first = api.get(REVIEWS+"?limit=1", headers=h).json()
    rest = api.get(REVIEWS+"?offset=1", headers=h).json()
    assert [r["review_id"] for r in first+rest] == [r[0] for r in sql(
        db, "SELECT review_id FROM reviews ORDER BY created_at DESC,review_id DESC")]
    assert "issues" not in first[0] and "comment" not in first[0]
    assert api.get(REVIEWS+"?batch_id=B002&status=PENDING_REVIEW", headers=h).json()[0]["review_id"] == ids[1]
    url = f"{REVIEWS}/{ids[0]}"
    for name in ("role", "owner", "reviewer_id", "reviewed_at", "status", "approved", "account_id"):
        check(api.post(url+"/approve", headers=h, json={"expected_version":1, name:"x"}), 422, "INVALID_ARGUMENT")
    for comment in ("", "  \n", "x"*501, None):
        check(api.post(url+"/return", headers=h, json={"expected_version":1, "comment":comment}),
              422, "INVALID_ARGUMENT")
    assert api.patch(url, headers=h, json={"status":"REVIEWED"}).status_code == 405
    assert api.post(REVIEWS, headers=h).status_code == 405
    check(api.post(url+"/approve", headers=h, json={"expected_version":2}), 409, "VERSION_CONFLICT")
    assert sql(db, "SELECT * FROM review_actions") == []


@pytest.mark.parametrize("action,status", [("approve","REVIEWED"), ("return","RETURNED")])
def test_terminal_and_lost_response(db, api, headers, action, status):
    rid = submit(db)
    url = REVIEWS+"/"+rid
    body = {"expected_version":1, "comment":"首次处理"}
    # 丢弃已实际提交的 HTTP 回包，通过独立连接判断是否已经提交。
    api.post(url+"/"+action, headers=headers["F1"], json=body)
    saved = final(db, rid)
    assert len(saved) == 1 and saved[0][:5] == (status, 2, "F1", status, "首次处理") and saved[0][5]
    check(api.post(url+"/"+action, headers=headers["F1"], json=body), 409, "ALREADY_PROCESSED")
    for attempt in ("approve","return"):
        check(api.post(url+"/"+attempt, headers=headers["F1"], json=dict(expected_version=2, comment="覆盖")),
              409, "ALREADY_PROCESSED")
    assert submit(db) == rid and final(db, rid) == saved
    assert api.get(REVIEWS+"?status="+status, headers=headers["U1"]).json()[0]["version"] == 2


def test_pending_reviews_across_material_versions(db, api, headers):
    employee, finance = headers["U1"], headers["F1"]
    old = submit(db)
    old_url = f"{REVIEWS}/{old}"
    original = api.get(old_url, headers=finance).json()
    assert original["status"] == "PENDING_REVIEW" and len(original["issues"]) == 3
    changed = api.patch(CLAIMS+"/BX102", headers=employee,
                        json={"expected_version": 1, "materials_complete": True})
    assert changed.json() == {"code": "UPDATED", "version": 2}

    new = submit(db)
    assert new != old
    pending = api.get(REVIEWS+"?batch_id=B001&status=PENDING_REVIEW", headers=finance).json()
    assert {row["review_id"] for row in pending} == {old, new}
    body = {"expected_version": 1}
    check(api.post(old_url+"/approve", headers=finance, json=body), 409, "MATERIAL_CHANGED")
    approved = api.post(f"{REVIEWS}/{new}/approve", headers=finance, json=body)
    assert approved.status_code == 200 and approved.json()["status"] == "REVIEWED"
    assert approved.json()["snapshot_hash"] != original["snapshot_hash"]
    assert len(approved.json()["issues"]) == 2
    assert final(db, old) == [("PENDING_REVIEW", 1, None, None, None, None)]

    returned = api.post(old_url+"/return", headers=finance, json={**body, "comment": "材料已更新"})
    assert returned.status_code == 200 and returned.json()["status"] == "RETURNED"
    history = api.get(old_url, headers=employee).json()
    assert not history["materials_current"] and history["issues"] == original["issues"]
    assert history["current_claims"] == approved.json()["current_claims"]
    assert next(c for c in history["current_claims"] if c["claim_id"] == "BX102")["materials_complete"]
    assert final(db, new)[0][0] == "REVIEWED"


def test_rules(db, api, headers, monkeypatch):
    url = REVIEWS+"/"+submit(db)
    monkeypatch.setattr(reviews, "RULE_VERSION", "next")
    h = headers["F1"]
    assert api.get(url, headers=h).json()["rules_current"] is False
    check(api.post(url+"/approve", headers=h, json={"expected_version":1}), 409, "RULE_CHANGED")
    assert api.post(url+"/return", headers=h, json=dict(expected_version=1, comment="规则变化")).json()[
        "status"] == "RETURNED"


def test_rollback_busy(db, api, headers):
    rid = submit(db)
    url = REVIEWS+"/"+rid+"/approve"
    pending = final(db, rid)
    with database.connection(db, "rw") as conn:
        conn.execute("BEGIN IMMEDIATE")
        check(api.post(url, headers=headers["F1"], json={"expected_version":1}), 503, "DB_BUSY")
        conn.execute("ROLLBACK")
    sql(db, """CREATE TRIGGER fail BEFORE INSERT ON review_actions
               BEGIN SELECT RAISE(ABORT,'private SQL details'); END""")
    response = api.post(url, headers=headers["F1"], json={"expected_version":1})
    check(response, 500, "INTERNAL_ERROR")
    assert "private" not in response.text and str(db) not in response.text
    assert final(db, rid) == pending and sql(db, "SELECT * FROM review_actions") == []
    sql(db, "DROP TRIGGER fail")
    assert api.post(url, headers=headers["F1"], json={"expected_version":1}).status_code == 200


def test_permissions_rechecked_inside_transaction(db, api, headers, monkeypatch):
    rid = submit(db)
    pending = final(db, rid)
    original = workflow.run_write

    def revoke(path, callback):
        sql(path, "DELETE FROM finance_scope WHERE finance_id='F1'")
        return original(path, callback)

    monkeypatch.setattr(workflow, "run_write", revoke)
    check(api.post(f"{REVIEWS}/{rid}/approve", headers=headers["F1"], json={"expected_version":1}),
          404, "NOT_FOUND")
    assert final(db, rid) == pending

    def disable(path, callback):
        sql(path, "UPDATE accounts SET enabled=0 WHERE account_id='U1'")
        return original(path, callback)

    monkeypatch.setattr("app.materials.run_write", disable)
    check(api.patch(CLAIMS+"/BX101", headers=headers["U1"], json=dict(expected_version=1, amount_cents=50)),
          401, "INVALID_TOKEN")
    assert sql(db, "SELECT version FROM claims WHERE claim_id='BX101'") == [(1,)]


@pytest.mark.parametrize("rival", ["approve", "return", "edit"])
def test_competition(db, api, headers, rival):
    sql(db, "INSERT INTO finance_scope VALUES ('F2','U1')")
    rid = submit(db)
    barrier = threading.Barrier(2, timeout=10)

    def send(who, action):
        barrier.wait()
        if action == "edit":
            return api.patch(CLAIMS+"/BX101", headers=headers["U1"], json=dict(expected_version=1, amount_cents=55))
        return api.post(f"{REVIEWS}/{rid}/{action}", headers=headers[who], json=dict(expected_version=1, comment=who))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send, "F1", "approve"), pool.submit(send, "F2", rival)]
        first, second = [f.result(timeout=15) for f in futures]
    saved = final(db, rid)
    assert len(saved) == 1
    status, version, reviewer, decision, comment, stamp = saved[0]
    if rival == "edit":
        assert second.status_code == 200
        assert sql(db, "SELECT version,amount_cents FROM claims WHERE claim_id='BX101'") == [(2, 55)]
        if first.status_code == 409:
            check(first, 409, "MATERIAL_CHANGED")
            assert saved[0] == ("PENDING_REVIEW", 1, None, None, None, None)
        else:
            assert first.status_code == 200 and reviewer == "F1" and status == "REVIEWED"
    else:
        assert sorted([first.status_code, second.status_code]) == [200, 409]
        loser = first if first.status_code == 409 else second
        check(loser, 409, "ALREADY_PROCESSED")
        assert reviewer == ("F1" if first.status_code == 200 else "F2")
        assert status == ("RETURNED" if reviewer == "F2" and rival == "return" else "REVIEWED")
    if reviewer:
        assert version == 2 and decision == status and comment == reviewer and stamp
    assert sql(db, "SELECT count(*) FROM review_actions") == [(int(reviewer is not None),)]
    print("competition", rival, first.status_code, second.status_code, status, reviewer, "version", version)


def legacy(path):
    # 精确还原 旧版双状态、十列主表，使用当前共用的材料及证据表结构。
    old = database.REVIEW_SCHEMA.replace(",'RETURNED'", "")
    old = old[:old.index("    version INTEGER GENERATED")] + old[old.index("    FOREIGN KEY"):]
    with database.connection(path, "rwc") as con:
        con.executescript(database.SCHEMA + old)
        database.seed(con)
    rid = submit(path)
    sql(path, "UPDATE reviews SET status='REVIEWED' WHERE review_id=?", (rid,))
    submit(path, batch="B002")
    return rid


def test_upgrade(tmp_path):
    path = tmp_path/"old.sqlite3"
    rid = legacy(path)
    sql(path, "CREATE INDEX old_review_status ON reviews(status)")
    saved = sql(path, "SELECT * FROM reviews ORDER BY review_id")
    issues = sql(path, "SELECT * FROM review_issues ORDER BY review_id,claim_id,issue_type")
    for _ in range(2):
        database.initialize(path)
        assert [row[:-1] for row in sql(path, "SELECT * FROM reviews ORDER BY review_id")] == saved
        assert sql(path, "SELECT * FROM review_issues ORDER BY review_id,claim_id,issue_type") == issues
    assert submit(path) == rid
    assert sql(path, "SELECT version FROM reviews WHERE review_id=?", (rid,)) == [(2,)]
    assert sql(path, "PRAGMA foreign_key_check") == [] and sql(path, "PRAGMA integrity_check") == [("ok",)]
    assert {"reviews_owner_time","old_review_status"} <= {row[1] for row in sql(path, "PRAGMA index_list(reviews)")}
    assert sql(path, "PRAGMA foreign_key_list(review_issues)")[0][2] == "reviews"
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        sql(path, """INSERT INTO reviews SELECT 'other',owner,batch_id,snapshot_hash,rule_version,
             status,checked,issue_count,created_at,first_request_id FROM reviews LIMIT 1""")
    assert len(list(tmp_path.glob("*.bak.sqlite3"))) == 1


def test_upgrade_rollback(tmp_path, monkeypatch):
    path = tmp_path/"old.sqlite3"
    legacy(path)
    with database.connection(path) as con:
        saved = list(con.iterdump())
    with monkeypatch.context() as scoped:
        scoped.setattr(database, "ACCESS_SCHEMA", database.ACCESS_SCHEMA+";INVALID SQL;")
        with pytest.raises(sqlite3.OperationalError):
            database.initialize(path)
    with database.connection(path) as con:
        assert list(con.iterdump()) == saved
    database.initialize(path)
    assert sql(path, "SELECT count(*) FROM reviews") == [(2,)]


LIVE_SERVER = """
import socket, sys, threading, uvicorn
from pathlib import Path
from app.main import create_app
path = Path(sys.argv[1])
sock = socket.socket()
sock.bind(('127.0.0.1', 0))
server = uvicorn.Server(uvicorn.Config(create_app(path), access_log=False, log_level='warning'))
def stop():
    sys.stdin.readline()
    server.should_exit = True
threading.Thread(target=stop, daemon=True).start()
path.with_suffix('.port').write_text(str(sock.getsockname()[1]))
server.run(sockets=[sock])
"""


@contextmanager
def live(db):
    proc = subprocess.Popen([sys.executable, "-c", LIVE_SERVER, str(db)], stdin=subprocess.PIPE)
    try:
        port_file = db.with_suffix(".port")
        deadline = time.monotonic()+20
        while not port_file.exists() or not port_file.stat().st_size:
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        with httpx.Client(base_url="http://127.0.0.1:"+port_file.read_text(),
                          trust_env=False, timeout=8) as client:
            while True:
                try:
                    assert client.get("/health").json() == {"status":"ok"}
                    break
                except httpx.ConnectError:
                    assert proc.poll() is None and time.monotonic() < deadline
                    time.sleep(0.05)
            yield client
    finally:
        try:
            proc.communicate(input=b"\n", timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        assert proc.returncode == 0


async def tool(client, name, **params):
    result = await asyncio.wait_for(client.call_tool(name, params), 15)
    assert not result.isError and result.structuredContent["trace"]
    return result.structuredContent


async def mcp_submit(db, reader, owner, batch):
    report = await tool(reader, "check_claims", batch_id=batch)
    assert report["issues"]
    grant = review_host.confirm(owner, report, lambda _: "确认提交 "+batch)
    async with review_host.session(db, owner, grant) as writer:
        created = await tool(writer, "create_review", batch_id=batch)
    assert created["code"] == "CREATED" and created["issues"]
    return created["review_id"], grant


async def live_flow(db, api, provisioned):
    async with review_host.session(db, "U1") as reader:
        rid, _ = await mcp_submit(db, reader, "U1", "B001")
        employee = login(api, provisioned, "U1")
        assert api.get(ME, headers=employee).json()["account_id"] == "U1"
        assert api.get(REVIEWS, headers=employee).json()[0]["review_id"] == rid
        finance = login(api, provisioned, "F1")
        url = REVIEWS+"/"+rid
        detail = api.get(url, headers=finance).json()
        assert len(detail["issues"]) == 3 and detail["materials_current"] and len(detail["current_claims"]) == 4
        body = dict(expected_version=1, comment="已核对")
        check(api.post(url+"/approve", headers=employee, json=body), 403, "FORBIDDEN")
        def lose_response(response):
            raise httpx.ReadError("模拟已提交后客户端未读到响应体")

        api.event_hooks["response"].append(lose_response)
        try:
            with pytest.raises(httpx.ReadError):
                api.post(url+"/approve", headers=finance, json=body)
        finally:
            api.event_hooks["response"].remove(lose_response)
        stored = final(db, rid)
        assert stored[0][:5] == ("REVIEWED", 2, "F1", "REVIEWED", "已核对")
        check(api.post(url+"/approve", headers=finance, json=body), 409, "ALREADY_PROCESSED")
        assert final(db, rid) == stored
        assert api.get(url, headers=employee).json()["reviewer_id"] == "F1"
        assert (await tool(reader, "get_review_status", review_id=rid))["status"] == "REVIEWED"
        assert final(db, rid)[0][:5] == ("REVIEWED", 2, "F1", "REVIEWED", "已核对")
        print("A", rid, "REVIEWED")

        rid, old = await mcp_submit(db, reader, "U1", "B002")
        url = REVIEWS+"/"+rid
        body = dict(expected_version=1, comment="请补凭证")
        returned = api.post(url+"/return", headers=finance, json=body).json()
        assert returned["status"] == "RETURNED"
        assert api.get(url, headers=employee).json()["comment"] == "请补凭证"
        assert reviews.create_review(db, "U1", "B002", old)["status"] == "RETURNED"
        updated = api.patch(CLAIMS+"/BX105", headers=employee,
                            json=dict(expected_version=1, materials_complete=True, voucher="V05"))
        assert updated.json()["version"] == 2
        async with review_host.session(db, "U1", old) as writer:
            assert (await tool(writer, "create_review", batch_id="B002"))["code"] == "MATERIAL_CHANGED"
        new, _ = await mcp_submit(db, reader, "U1", "B002")
        assert new != rid
        previous = api.get(url, headers=employee).json()
        assert previous["issues"] == returned["issues"] and previous["status"] == "RETURNED"
        assert not previous["materials_current"]
        assert api.patch(CLAIMS+"/BX106", headers=employee,
                         json=dict(expected_version=1, voucher="V06")).status_code == 200
        report = await tool(reader, "check_claims", batch_id="B002")
        assert report["issues"] == []
        assert final(db, rid)[0][:5] == ("RETURNED", 2, "F1", "RETURNED", "请补凭证")
        print("B", rid, "RETURNED", new, "new, then no issues")

    async with review_host.session(db, "U2") as reader:
        rid, _ = await mcp_submit(db, reader, "U2", "B900")
        u2, f2 = login(api, provisioned, "U2"), login(api, provisioned, "F2")
        url = REVIEWS+"/"+rid
        assert api.patch(CLAIMS+"/BX202", headers=u2, json=dict(expected_version=1, amount_cents=5679)).status_code == 200
        check(api.post(url+"/approve", headers=f2, json={"expected_version":1}), 409, "MATERIAL_CHANGED")
        assert final(db, rid) == [("PENDING_REVIEW", 1, None, None, None, None)]
        print("C", rid, "409 MATERIAL_CHANGED")
        assert api.post(url+"/return", headers=f2, json=dict(expected_version=1, comment="材料已变")).json()[
            "status"] == "RETURNED"
        assert (await tool(reader, "get_review_status", review_id=rid))["status"] == "RETURNED"


def test_live_uvicorn_and_mcp(db, provisioned):
    with live(db) as api:
        assert api.get("/docs").status_code == 200
        schema = api.get("/openapi.json").json()
        assert schema["components"]["securitySchemes"]["OAuth2PasswordBearer"]["flows"]["password"][
            "tokenUrl"] == LOGIN
        assert schema["paths"][ME]["get"]["security"]
        check(api.get(ME), 401, "INVALID_TOKEN")
        asyncio.run(live_flow(db, api, provisioned))
    assert sql(db, """SELECT (SELECT count(*) FROM reviews),
               (SELECT count(*) FROM review_issues),count(*) FROM review_actions""") == [(4, 8, 3)]
