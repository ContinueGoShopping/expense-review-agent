"""批次查询 stdio 入口。一个进程绑定一个模拟身份。"""
import os
from time import perf_counter
from pathlib import Path
from typing import Any
from app.mcp_schema import StrictMCP

from app import audit
from app.database import DB
from app.tools import claims

if os.getenv("ZHIPU_API_KEY"):
    raise RuntimeError("拒绝带模型密钥启动服务")
OWNER = os.environ["EXPENSE_USER"]
PATH = Path(os.getenv("EXPENSE_DB", DB))
if OWNER not in {"U1", "U2"}:
    raise RuntimeError("未知模拟身份")


class BatchServer(StrictMCP):
    async def call_tool(self, name, arguments):
        start = perf_counter()
        try:
            if set(arguments or {}) != {"batch_id"}:
                raise ValueError
            claims.validate_batch(arguments["batch_id"])
        except ValueError:
            audit.emit(PATH.parent, "mcp_rejected", entrypoint="mcp", actor_id=OWNER, tool=name,
                       code="INVALID_ARGUMENT", authorization="invalid", duration_ms=audit.elapsed(start))
            raise ValueError("仅接受 batch_id") from None
        return await super().call_tool(name, arguments)


server = BatchServer("expense", log_level="WARNING")


def audited(tool, action, batch_id):
    start = perf_counter()
    try:
        result = action(PATH, OWNER, batch_id)
    except Exception:
        audit.emit(PATH.parent, "mcp_rejected", entrypoint="mcp", actor_id=OWNER, tool=tool,
                   code="TOOL_ERROR", duration_ms=audit.elapsed(start))
        raise RuntimeError("TOOL_ERROR") from None
    return audit.mcp(PATH.parent, tool, OWNER, start, result)


@server.tool()
def list_claims(batch_id: claims.Batch) -> dict[str, Any]:
    """列出当前用户指定批次（如 B001）的报销申请及金额（分）。仅用于查询列表。"""
    return audited("list_claims", claims.list_claims, batch_id)


@server.tool()
def check_claims(batch_id: claims.Batch) -> dict[str, Any]:
    """核验当前用户指定批次（如 B001）的缺失材料、空编号及疑似重复凭证，返回异常与证据。"""
    return audited("check_claims", claims.check_claims, batch_id)


if __name__ == "__main__":
    server.run(transport="stdio")
