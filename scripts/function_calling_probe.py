import json
from app.tools.claim_status import Query, get_claim_status
from scripts.settings import ask, require_key, show

ALLOWED = {"get_claim_status": get_claim_status}
TOOLS = [{"type": "function", "function": {
    "name": "get_claim_status", "description": get_claim_status.__doc__,
    "parameters": Query.model_json_schema()}}]
QUESTIONS = ["请帮我查询报销单BX001当前的审核状态。", "你好，请简单介绍一下你自己。",
             "请查询报销单BX999的审核状态。"]


def run(question):
    messages = [{"role": "system", "content": "用中文简答。审核状态只能据工具结果回答，查不到时明确说明。"},
                {"role": "user", "content": question}]
    show(question)
    for turn in range(1, 4):
        msg = ask(messages, tools=TOOLS, tool_choice="auto")
        show("轮次", turn, "工具数", len(msg.tool_calls or []))
        if not msg.tool_calls:
            show("回答", msg.content)
            return
        messages.append(msg.model_dump(exclude_none=True))
        for call in msg.tool_calls:
            name = call.function.name
            if name not in ALLOWED or not call.id:
                raise ValueError("拒绝未知工具或无 ID 的请求")
            args = Query.model_validate_json(call.function.arguments)
            result = ALLOWED[name](**args.model_dump())
            show(call.id, name, args, result)
            messages.append({"role": "tool", "tool_call_id": call.id,
                             "content": json.dumps(result, ensure_ascii=False)})
    raise RuntimeError("超出轮数")


if __name__ == "__main__":
    require_key()
    failed = False
    for question in QUESTIONS:
        try:
            run(question)
        except (Exception, SystemExit) as error:
            show("中止", error if isinstance(error, SystemExit) else type(error).__name__)
            failed = True
    raise SystemExit(int(failed))
