"""仅显式 --online 时调用智谱。"""
import argparse
import asyncio
import json
from app.audit import since

from scripts.run_agent import (ToolRegistry, configure, connect_mcp_servers, logger,
                               require_key, run_case, show, HOME)

CASES = [
    ("请列出批次 B001 的报销单号和金额。", "list_claims", "B001"),
    ("请检查 B001 哪些报销单缺少材料，只列材料问题。", "check_claims", "B001"),
    ("请查 B001 有哪些疑似重复凭证，给出凭证号和相关单号。", "check_claims", "B001"),
    ("请列出 B999 批次的报销单。", "list_claims", "B999"),
    ("你好。", None, None),
]
PROMPT = ("用中文简答。批次数据只能根据实际工具结果回答，只回答所问。"
          "found=false 时说当前用户未找到该批次。重复凭证仅提示疑似风险。")


def verify(result, expected, batch, events):
    requests = [call for m in result.messages for call in m.get("tool_calls") or []]
    replies = [m for m in result.messages if m.get("role") == "tool"]
    if result.stop_reason != "completed":
        return False
    if not expected:
        return not requests and not replies and not result.tools_used
    if len(requests) != 1 or len(replies) != 1:
        return False
    call, reply = requests[0], replies[0]
    fn = call["function"]
    data = json.loads(reply["content"])
    return (call["id"] == reply["tool_call_id"] and fn["name"] == "mcp_expense_" + expected
            and json.loads(fn["arguments"]) == {"batch_id": batch}
            and data["batch_id"] == batch and data["found"] == (batch != "B999")
            and any(e.get("tool") == expected and e["batch_id"] == batch
                    and e["trace"] == data["trace"] for e in events))


async def main(online):
    logger.remove()
    cfg = configure(require_key() if online else None)
    server = cfg.tools.mcp_servers["expense"]
    server.args = ["-m", "app.batch_server"]
    server.env = {"EXPENSE_USER": "U1"}
    server.enabled_tools = ["list_claims", "check_claims"]
    tools = ToolRegistry()
    links = await asyncio.wait_for(connect_mcp_servers(cfg.tools.mcp_servers, tools), 35)
    try:
        names = sorted(item["function"]["name"] for item in tools.get_definitions())
        print(names)
        if names != ["mcp_expense_check_claims", "mcp_expense_list_claims"] or sorted(tools.tool_names) != names:
            raise RuntimeError("工具范围不符")
        if not online:
            for name in names:
                print(await tools.execute(name, {"batch_id": "B001"}))
            return
        passed = 0
        audit = HOME / "server.jsonl"
        for question, expected, batch in CASES:
            offset = audit.stat().st_size if audit.exists() else 0
            result = await run_case(cfg, tools, question, PROMPT)
            events = since(audit, offset)
            ok = verify(result, expected, batch, events)
            show("轨迹校验", ok)
            passed += ok
        if passed != len(CASES):
            raise SystemExit(f"轨迹通过 {passed}/{len(CASES)}")
    finally:
        for link in links.values():
            await link.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--online", action="store_true")
    try:
        asyncio.run(main(parser.parse_args().online))
    except Exception as exc:
        raise SystemExit(type(exc).__name__) from None
