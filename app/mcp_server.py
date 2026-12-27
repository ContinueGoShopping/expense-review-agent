import os
from time import perf_counter
from pathlib import Path

from app.mcp_schema import StrictMCP
from app.tools import claim_status
from app.audit import mcp

if os.getenv("ZHIPU_API_KEY"):
    raise RuntimeError("拒绝带模型密钥启动服务")

audit = Path(__file__).resolve().parents[1] / ".runtime" / "server.jsonl"


class ClaimServer(StrictMCP):
    async def call_tool(self, name, arguments):
        # FastMCP 的函数参数解析可能忽略额外字段，先验证整个对象。
        try:
            claim_status.Query.model_validate(arguments)
        except ValueError:
            raise ValueError("INVALID_ARGUMENT") from None
        return await super().call_tool(name, arguments)


server = ClaimServer("expense", log_level="WARNING")


@server.tool(description=claim_status.get_claim_status.__doc__)
def get_claim_status(claim_id: claim_status.ClaimID) -> dict[str, str | bool | None]:
    start = perf_counter()
    return mcp(audit.parent, "get_claim_status", None, start, claim_status.get_claim_status(claim_id))


if __name__ == "__main__":
    server.run(transport="stdio")
