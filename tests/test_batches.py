import asyncio
import json
import sqlite3
import sys
from contextlib import closing

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import ValidationError

from app.database import initialize
from app.tools.claims import check_claims, list_claims


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "模拟 数据.sqlite3"
    initialize(path)
    return path


def test_seed(db):
    initialize(db)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*),min(version) FROM claims").fetchone() == (9, 1)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_ownership_and_projection(db):
    rows = list_claims(db, "U1", "B001")["claims"]
    assert [r["claim_id"] for r in rows] == ["BX101", "BX102", "BX103", "BX104"]
    assert rows[0] == dict(claim_id="BX101", amount_cents=12500, materials_complete=True, voucher="V01")
    assert [r["claim_id"] for r in list_claims(db, "U2", "B001")["claims"]] == ["BX201"]
    assert not check_claims(db, "U2", "B001")["issues"]


def test_missing_private_and_empty(db):
    for batch in ("B999", "B900"):
        assert list_claims(db, "U1", batch) == {"batch_id": batch, "found": False, "claims": []}
        assert check_claims(db, "U1", batch) == dict(batch_id=batch, found=False, checked=0, issues=[])
    assert list_claims(db, "U1", "B003") == dict(batch_id="B003", found=True, claims=[])


def test_rules(db):
    result = check_claims(db, "U1", "B001")
    assert result["checked"] == 4
    missing, first, second = result["issues"]
    assert missing["claim_id"] == "BX102" and missing["type"] == "MISSING_MATERIALS"
    assert missing["evidence"] == {"materials_complete": False}
    assert [first["claim_id"], second["claim_id"]] == ["BX103", "BX104"]
    for item in (first, second):
        assert item["type"] == "DUPLICATE_VOUCHER" and item["reason"]
        assert item["evidence"] == {"voucher": "V03", "claims": ["BX103", "BX104"]}


def test_multiple_and_blank(db):
    issues = check_claims(db, "U1", "B002")["issues"]
    assert [(i["claim_id"], i["type"]) for i in issues] == [
        ("BX105", "MISSING_MATERIALS"), ("BX105", "EMPTY_VOUCHER"), ("BX106", "EMPTY_VOUCHER")]


@pytest.mark.parametrize("bad", [None, 1, "", "B01", "B001' OR 1=1 --"])
def test_input(db, bad):
    for fn in (list_claims, check_claims):
        with pytest.raises(ValidationError):
            fn(db, "U1", bad)


async def protocol(db):
    params = StdioServerParameters(command=sys.executable, args=["-m", "app.batch_server"],
                                   env={"EXPENSE_USER": "U1", "EXPENSE_DB": str(db)})
    async with asyncio.timeout(35), stdio_client(params) as io, ClientSession(*io) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        assert sorted(t.name for t in tools) == ["check_claims", "list_claims"]
        for tool in tools:
            assert list(tool.inputSchema["properties"]) == ["batch_id"]
            assert tool.inputSchema.get("additionalProperties") is False
            for bad in [{}, {"batch_id": "B001", "user_id": "U2"}, {"batch_id": "bad"}]:
                assert (await session.call_tool(tool.name, bad)).isError
            private = await session.call_tool(tool.name, {"batch_id": "B900"})
            assert private.structuredContent["found"] is False
            reply = await session.call_tool(tool.name, {"batch_id": "B001"})
            data = reply.structuredContent
            trace = data.pop("trace")
            fn = {"list_claims": list_claims, "check_claims": check_claims}[tool.name]
            assert data == fn(db, "U1", "B001")
            lines = (db.parent / "server.jsonl").read_text("utf8").splitlines()
            assert json.loads(lines[-1])["trace"] == trace


def test_stdio(db):
    asyncio.run(protocol(db))
