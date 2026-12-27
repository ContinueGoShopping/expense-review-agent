from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

CLAIMS = {"BX001": "待审核", "BX002": "材料不完整", "BX003": "已完成初审"}
ClaimID = Annotated[str, Field(strict=True, pattern=r"^BX[0-9]{3}$")]


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_id: ClaimID


def get_claim_status(claim_id: ClaimID) -> dict:
    """按报销单号（如 BX001）查询审核状态，仅在用户需要查询时调用。"""
    key = Query(claim_id=claim_id).claim_id
    status = CLAIMS.get(key)
    return {"claim_id": key, "status": status, "found": status is not None,
            "trace": uuid4().hex}
