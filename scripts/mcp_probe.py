import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def probe():
    params = StdioServerParameters(command=sys.executable, args=["-m", "app.mcp_server"],
                                   cwd=str(Path(__file__).resolve().parents[1]))
    async with asyncio.timeout(35), stdio_client(params) as streams, ClientSession(*streams) as session:
        hello = await session.initialize()
        tools = (await session.list_tools()).tools
        print(hello.protocolVersion, [t.name for t in tools])
        assert [t.name for t in tools] == ["get_claim_status"]
        tool = tools[0]
        schema = tool.inputSchema
        print(tool.description, schema)
        assert "审核" in tool.description and schema["required"] == ["claim_id"]
        assert schema["properties"]["claim_id"]["pattern"] == "^BX[0-9]{3}$"
        assert schema["additionalProperties"] is False
        for key, expected in [("BX001", "待审核"), ("BX002", "材料不完整"), ("BX999", None)]:
            reply = await session.call_tool(tool.name, {"claim_id": key})
            data = reply.structuredContent
            print(data)
            assert not reply.isError and data["claim_id"] == key
            assert data["status"] == expected and data["found"] == (expected is not None)
            assert len(data["trace"]) == 32
        for bad in [{}, {"claim_id": "bad"}, {"claim_id": 1}, {"claim_id":"BX001","role":"FINANCE"}]:
            reply = await session.call_tool(tool.name, bad)
            print(bad, "isError", reply.isError)
            assert reply.isError


if __name__ == "__main__":
    asyncio.run(probe())
