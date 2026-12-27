import os
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from dotenv import dotenv_values
from openai import OpenAI, APIConnectionError, APITimeoutError, APIStatusError

ROOT = Path(__file__).resolve().parents[1]
URL = "https://open.bigmodel.cn/api/paas/v4"


@dataclass(frozen=True)
class ModelConfig:
    key: str = field(default="", repr=False)
    model: str = "glm-4.5-flash"


@cache
def online_config():
    """仅显式在线入口加载本进程配置。离线注册工具不访问 .env。"""
    values = dotenv_values(ROOT / ".env", encoding="utf-8-sig", interpolate=False)
    if (os.getenv("ZHIPU_BASE_URL") or values.get("ZHIPU_BASE_URL") or URL).rstrip("/") != URL:
        raise SystemExit("仅允许智谱通用接口")
    return ModelConfig(
        key=(os.getenv("ZHIPU_API_KEY") or values.get("ZHIPU_API_KEY") or "").strip(),
        model=os.getenv("ZHIPU_MODEL") or values.get("ZHIPU_MODEL") or ModelConfig.model,
    )


def require_key():
    config = online_config()
    if not config.key:
        raise SystemExit("BLOCKED 请在项目 .env 填写 ZHIPU_API_KEY")
    print("智谱", config.model)
    return config


def show(*parts):
    text = " ".join(map(str, parts))
    key = online_config().key
    print((text.replace(key, "***") if key else text)[:650])


def ask(messages, **options):
    config = online_config()
    try:
        with OpenAI(api_key=config.key, base_url=URL, timeout=40, max_retries=0) as client:
            result = client.chat.completions.create(
                model=config.model, messages=messages, max_tokens=512,
                extra_body={"thinking": {"type": "disabled"}}, **options)
        if not result.choices:
            raise SystemExit("空响应")
        msg = result.choices[0].message
        if not msg.tool_calls and not (msg.content or "").strip():
            raise SystemExit("没有回答或工具请求")
        return msg
    except APITimeoutError:
        raise SystemExit("智谱请求超时") from None
    except APIConnectionError:
        raise SystemExit("智谱网络连接异常") from None
    except APIStatusError as error:
        hints = {401: "认证失败", 403: "无模型权限", 404: "模型或接口不存在",
                 429: "额度不足或限流", 400: "检查模型、权限和请求参数"}
        raise SystemExit(hints.get(error.status_code, f"HTTP {error.status_code}")) from None
    except Exception as error:
        raise SystemExit(type(error).__name__) from None
