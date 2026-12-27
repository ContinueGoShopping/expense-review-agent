"""三个入口共用严格的参数声明，执行时仍由各入口校验名称和取值。"""
from mcp.server.fastmcp import FastMCP


class StrictMCP(FastMCP):
    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema["additionalProperties"] = False
        return tools
