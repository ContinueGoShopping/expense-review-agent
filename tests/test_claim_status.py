import asyncio
import pytest
from pydantic import ValidationError
from app.tools.claim_status import get_claim_status
from scripts.mcp_probe import probe


@pytest.mark.parametrize("key,status", [("BX001", "待审核"), ("BX002", "材料不完整"),
                                        ("BX003", "已完成初审"), ("BX999", None)])
def test_lookup(key, status):
    record = get_claim_status(key)
    assert record["claim_id"] == key and record["status"] == status
    assert record["found"] == (status is not None)


@pytest.mark.parametrize("bad", ["", "BX01", "BX1234", None, 123])
def test_invalid(bad):
    with pytest.raises(ValidationError):
        get_claim_status(bad)


def test_protocol():
    asyncio.run(probe())
