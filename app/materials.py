"""仅限可信宿主调用。身份来自会话，材料变更字典不接受身份或版本字段。"""
import sqlite3
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.database import CommitUnknown, WriteBusy, run_write
from app.tools.claims import Batch
from app.tools.claim_status import ClaimID

MAX_INTEGER = 2**63 - 1


class Changes(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    amount_cents: int | None = Field(default=None, gt=0, le=MAX_INTEGER)
    voucher: str | None = Field(default=None, max_length=128)
    materials_complete: bool | None = None


class Edit(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    batch_id: Batch
    claim_id: ClaimID
    expected_version: int = Field(gt=0, lt=MAX_INTEGER)
    changes: Changes


def update_claim(path: Path, owner: str, batch_id: str, claim_id: str,
                 expected_version: int, changes: dict, *, authorize=None):
    if owner not in ("U1", "U2"):
        return dict(ok=False, code="NOT_FOUND")
    try:
        edit = Edit(batch_id=batch_id, claim_id=claim_id,
                    expected_version=expected_version, changes=changes)
    except ValidationError:
        return dict(ok=False, code="INVALID_ARGUMENT")
    patch = edit.changes.model_dump(exclude_unset=True)
    if not patch or any(v is None and k != "voucher" for k, v in patch.items()):
        return dict(ok=False, code="INVALID_ARGUMENT")

    def apply(db):
        if authorize is not None:
            authorize(db)
        scope = (claim_id, owner, batch_id)
        row = db.execute("""
            SELECT amount_cents,voucher,materials_complete,version FROM claims
            WHERE claim_id=? AND owner=? AND batch_id=?
        """, scope).fetchone()
        if row is None:
            return dict(ok=False, code="NOT_FOUND")
        values = (patch.get("amount_cents", row[0]), patch.get("voucher", row[1]),
                  patch.get("materials_complete", row[2]))
        if values == row[:3]:
            if row[3] != expected_version:
                return dict(ok=False, code="VERSION_CONFLICT")
            return dict(ok=True, code="UNCHANGED", version=row[3])
        cursor = db.execute("""
            UPDATE claims SET amount_cents=?, voucher=?, materials_complete=?, version=version+1
            WHERE claim_id=? AND owner=? AND batch_id=? AND version=?
        """, (*values, *scope, expected_version))
        if cursor.rowcount != 1:
            return dict(ok=False, code="VERSION_CONFLICT")
        return dict(ok=True, code="UPDATED", version=expected_version + 1)

    try:
        return run_write(path, apply)
    except WriteBusy as exc:
        return exc.result()
    except CommitUnknown:
        return dict(ok=False, code="UNKNOWN")
    except sqlite3.OperationalError:
        return dict(ok=False, code="DB_UNAVAILABLE")
    except sqlite3.Error:
        return dict(ok=False, code="INTERNAL_ERROR")
