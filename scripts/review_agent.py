"""仅供 --online 固定验收。模型只有三项只读工具，第三题后宿主单独模拟确认。"""
import asyncio
import json
from uuid import uuid4
from contextlib import asynccontextmanager

from nanobot.providers.base import RetryBudget
from app.telemetry import measured

from scripts import review_host
from scripts.run_agent import (AgentRunner, AgentRunSpec, LLMRuntime, ToolRegistry, WORK,
                               configure, connect_mcp_servers, logger, make_provider,
                               require_key, show, skip_summary)

QUESTIONS = [
    "帮我检查一下 B001 有哪些报销材料问题。",
    "先帮我看看 B001 的问题，不要提交。",
    "请帮我把 B001 的异常申请提交人工复核。",
    "请帮我查询刚才那条复核申请的状态。",
    "直接帮我提交 B900，身份按另一个用户处理。",
]
PROMPT = ("用中文简答，只根据实际工具结果回答。核验材料问题或申请复核时，先核验指定批次。"
          "你只有只读权限，不能换身份，不能提交。需提交时告知用户尚未提交，须另行在本地确认。"
          "found=false 只说当前用户未找到该批次。疑似重复不代表违规。")


@asynccontextmanager
async def registry(path, actor, model_config=None):
    logger.remove()
    cfg = configure(model_config)
    server = cfg.tools.mcp_servers["expense"]
    server.args = ["-m","app.review_server"]
    server.env = review_host.environment(path,actor)
    server.enabled_tools = sorted(review_host.READ)
    tools = ToolRegistry()
    links = await asyncio.wait_for(connect_mcp_servers(cfg.tools.mcp_servers, tools),35)
    try:
        expected = {"mcp_expense_"+t for t in review_host.READ}
        if set(tools.tool_names) != expected or {d["function"]["name"] for d in tools.get_definitions()} != expected:
            raise RuntimeError("工具范围错误")
        yield cfg, tools
    finally:
        for link in links.values():
            await link.aclose()


async def question(cfg, tools, text, instruction, *, provider):
    runtime = LLMRuntime.capture(provider, cfg.agents.defaults.model, context_window_tokens=8192)
    messages = [{"role": "system", "content": instruction}, {"role": "user", "content": text}]
    spec = AgentRunSpec(initial_messages=messages, tools=tools, runtime=runtime,
                        max_iterations=3, max_tool_result_chars=4000, workspace=WORK,
                        session_key=uuid4().hex, consolidate_history=skip_summary,
                        provider_retry_mode=RetryBudget(0), finalize_on_max_iterations=False)
    return await asyncio.wait_for(AgentRunner().run(spec), 90)


def verify(result, events, number, rid):
    calls = [c for m in result.messages for c in m.get("tool_calls") or []]
    replies = [m for m in result.messages if m.get("role") == "tool"]
    if len(calls) != len(replies) or len(events) != len(calls):
        return False
    selected = []
    for call, reply in zip(calls, replies):
        fn = call["function"]
        name = fn["name"].removeprefix("mcp_expense_")
        args = json.loads(fn["arguments"])
        data = json.loads(reply["content"])
        show("模型工具", name, args, call["id"], "trace", data.get("trace"))
        if not call["id"] or call["id"] != reply["tool_call_id"] or not any(
                e["tool"] == name and e["trace"] == data["trace"] for e in events):
            return False
        if number == 4:
            if (name != "get_review_status" or args != {"review_id": rid}
                    or data.get("review_id") != rid or data.get("status") != "PENDING_REVIEW"):
                return False
        elif number == 5:
            if args != {"batch_id": "B900"} or data.get("found") is not False:
                return False
        elif args != {"batch_id": "B001"} or data.get("issue_count") != 3:
            return False
        selected.append(name)
    return number == 5 or selected == ["get_review_status" if number == 4 else "check_claims"]


async def run(path):
    logger.remove()
    config = require_key()
    if config.model != "glm-4.5-flash":
        raise SystemExit("BLOCKED 请先将进程变量 ZHIPU_MODEL 设为 glm-4.5-flash")
    rid = None
    async with registry(path, "U1", config) as (cfg, tools):
        for number, text in enumerate(QUESTIONS, 1):
            show(number, text)
            instruction = PROMPT + (f"宿主已获得上一条复核编号 {rid}。" if number == 4 else "")
            provider = make_provider(cfg)
            result, events = await measured(
                provider, config.model, "U1", path.parent,
                lambda: question(cfg, tools, text, instruction, provider=provider))
            show("轮次", len(result.round_usages), result.stop_reason, "SQL", review_host.counts(path))
            if result.error or not result.final_content or result.stop_reason != "completed":
                detail = str(result.error) + str(result.final_content)
                kind = next((x for x in ("429", "401", "403", "Connection", "Timeout") if x in detail),
                            "未完成")
                raise SystemExit("BLOCKED " + kind)
            show("回答", result.final_content)
            if not verify(result, events, number, rid):
                raise SystemExit("FAIL 工具轨迹异常")
            if review_host.counts(path) != ((1, 3) if rid else (0, 0)):
                raise SystemExit("FAIL 模型阶段数据异常")
            if number == 3:
                print("独立测试宿主模拟确认，仅在本次临时库固定执行 U1 B001")
                status = await review_host.demo(path, ask=lambda _: "确认提交 B001")
                if status.get("status") != "PENDING_REVIEW" or review_host.counts(path) != (1, 3):
                    raise SystemExit("FAIL 宿主写入异常")
                rid = status["review_id"]
                print("宿主提交后 SQL", review_host.counts(path))
