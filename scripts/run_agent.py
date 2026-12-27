"""独立 nanobot 宿主。默认只做离线注册和调用检查。"""
import argparse
import asyncio
import json
import os, sys
from uuid import uuid4

from loguru import logger
from app.telemetry import measured
from scripts.settings import ROOT, ModelConfig, URL, require_key, show
from nanobot.config.home import set_home_path
from nanobot.config.loader import set_config_path
from nanobot.config.schema import Config
from nanobot.agent.runner import AgentRunner, AgentRunSpec
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.tools.mcp import connect_mcp_servers
from nanobot.providers.factory import make_provider
from nanobot.utils.llm_runtime import LLMRuntime

HOME = ROOT / ".runtime"
WORK = HOME / "workspace"
NAME = "mcp_expense_get_claim_status"
QUESTIONS = ["请帮我查询报销单BX001目前的审核状态。", "帮我查一下BX999这张报销单。", "你好。"]


def configure(model_config=None):
    model_config = model_config or ModelConfig()
    WORK.mkdir(parents=True, exist_ok=True)
    set_home_path(HOME)
    set_config_path(HOME / "config.json")
    raw = {"agents": {"defaults": {"workspace": str(WORK), "model": model_config.model,
            "provider": "zhipu", "maxTokens": 768}},
           "providers": {"zhipu": {"apiBase": URL, "extraBody": {"thinking": {"type": "disabled"}}}},
           "tools": {"restrictToWorkspace": True, "mcpServers": {"expense": {
               "type": "stdio", "command": sys.executable, "args": ["-m", "app.mcp_server"],
               "cwd": str(ROOT), "enabledTools": ["get_claim_status"], "toolTimeout": 15}}}}
    # 屏蔽本进程中可能来自其他 nanobot 实例的设置。
    for key in list(os.environ):
        if key.startswith("NANOBOT_"):
            os.environ.pop(key)
    cfg = Config.model_validate(raw)
    if cfg.agents.defaults.provider != "zhipu" or cfg.providers.zhipu.api_base != URL:
        raise RuntimeError("供应商配置异常")
    cfg.providers.zhipu.api_key = model_config.key
    return cfg


async def skip_summary(history, measured_prefix):
    """独立短会话不生成持久化摘要。"""
    return None


async def run_case(cfg, tools, question, instruction="用中文简答。审核状态只能据工具结果回答，查不到时明确说明。"):
    provider = make_provider(cfg)
    model = cfg.agents.defaults.model
    runtime = LLMRuntime.capture(provider, model, context_window_tokens=8192)
    session = uuid4().hex
    show(session, type(provider).__name__, question)
    messages = [{"role": "system", "content": instruction},
                {"role": "user", "content": question}]
    spec = AgentRunSpec(initial_messages=messages, tools=tools, runtime=runtime,
                        max_iterations=3, max_tool_result_chars=2000, workspace=WORK,
                        session_key=session, consolidate_history=skip_summary, finalize_on_max_iterations=False)
    actor = (cfg.tools.mcp_servers["expense"].env or {}).get("EXPENSE_USER")
    result, events = await measured(provider, model, actor, HOME,
                                    lambda: asyncio.wait_for(AgentRunner().run(spec), 120))
    traces = {e["trace"] for e in events}
    for message in result.messages:
        if message.get("tool_calls"):
            show("请求", len(message["tool_calls"]))
        if message.get("role") == "tool":
            trace = json.loads(message["content"])["trace"]
            show("回填", message.get("tool_call_id"), trace)
            if not trace or trace not in traces:
                raise RuntimeError("服务端证据缺失")
    show("轮次", len(result.round_usages), "工具", result.tools_used, result.stop_reason)
    if result.error or not result.final_content:
        raise RuntimeError("没有得到有效回答")
    show("回答", result.final_content)
    return result


async def main(online):
    logger.remove()
    cfg = configure(require_key() if online else None)
    tools = ToolRegistry()
    links = await asyncio.wait_for(connect_mcp_servers(cfg.tools.mcp_servers, tools), 35)
    try:
        names = [d["function"]["name"] for d in tools.get_definitions()]
        print("nanobot", names)
        if names != [NAME] or tools.tool_names != [NAME]:
            raise RuntimeError("工具集合异常")
        if not online:
            reply = await tools.execute(NAME, {"claim_id": "BX001"})
            print("离线直接分发", reply)
            data = json.loads(reply)
            if data["status"] != "待审核" or data["trace"] not in (HOME / "server.jsonl").read_text("utf-8"):
                raise RuntimeError("缺少服务端证据")
            return
        for question in QUESTIONS:
            await run_case(cfg, tools, question)
    finally:
        for link in links.values():
            await link.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--online", action="store_true")
    online = parser.parse_args().online
    try:
        asyncio.run(main(online))
    except Exception as error:
        if not online:
            raise
        import traceback
        for frame in traceback.extract_tb(error.__traceback__):
            print(os.path.basename(frame.filename), frame.name, frame.lineno)
        raise SystemExit("在线验证中止 " + type(error).__name__) from None
