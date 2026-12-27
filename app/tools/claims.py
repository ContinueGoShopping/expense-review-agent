"""不依赖 MCP 或模型的只读业务函数。"""
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Annotated

from pydantic import Field, TypeAdapter

from app.database import connection

Batch = Annotated[str, Field(strict=True, pattern=r"^B[0-9]{3}$")]
validate_batch = TypeAdapter(Batch).validate_python


def read_batch(db: sqlite3.Connection, owner: str, batch_id: Batch) -> dict:
    batch_id = validate_batch(batch_id)
    rows = db.execute("""
        SELECT c.claim_id, c.amount_cents, c.voucher, c.materials_complete, c.version
        FROM batches b LEFT JOIN claims c
          ON c.owner=b.owner AND c.batch_id=b.batch_id
        WHERE b.owner=? AND b.batch_id=? ORDER BY c.claim_id
    """, (owner, batch_id)).fetchall()
    items = [{"claim_id": key, "amount_cents": cents, "voucher": code,
              "materials_complete": bool(complete), "version": version}
             for key, cents, code, complete, version in rows if key is not None]
    return {"batch_id": batch_id, "found": bool(rows), "claims": items}


def project(batch):
    items = [{"claim_id": r["claim_id"], "amount_cents": r["amount_cents"],
              "voucher": (r["voucher"] or "").strip().upper(),
              "materials_complete": r["materials_complete"]} for r in batch["claims"]]
    return {**batch, "claims": items}


def list_claims(path: Path, owner: str, batch_id: Batch) -> dict:
    with connection(path) as db:
        return project(read_batch(db, owner, batch_id))


def check_claims(path: Path, owner: str, batch_id: Batch) -> dict:
    return evaluate(list_claims(path, owner, batch_id))


def evaluate(batch: dict) -> dict:
    """核验已规范化的批次，不读取数据库。"""
    groups = defaultdict(list)
    for row in batch["claims"]:
        if row["voucher"]:
            groups[row["voucher"]].append(row["claim_id"])

    issues = []
    for row in batch["claims"]:
        key, code = row["claim_id"], row["voucher"]
        if not row["materials_complete"]:
            issues.append({"claim_id": key, "type": "MISSING_MATERIALS",
                           "reason": "材料不完整", "evidence": {"materials_complete": False}})
        if not code:
            issues.append({"claim_id": key, "type": "EMPTY_VOUCHER",
                           "reason": "凭证编号为空", "evidence": {"voucher": ""}})
        elif len(groups[code]) > 1:
            issues.append({"claim_id": key, "type": "DUPLICATE_VOUCHER",
                           "reason": "同批次凭证编号重复，需复核",
                           "evidence": {"voucher": code, "claims": groups[code]}})
    return {"batch_id": batch["batch_id"], "found": batch["found"],
            "checked": len(batch["claims"]), "issues": issues}
