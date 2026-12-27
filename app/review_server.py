"""复核独立 stdio 入口。授权进程仅提供受限创建工具。"""
import os
import sqlite3
from time import perf_counter
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.mcp_schema import StrictMCP

from app import audit, reviews
from app.tools import claims

if "ZHIPU_API_KEY" in os.environ:
    raise RuntimeError("拒绝带模型密钥启动服务")
OWNER = os.environ["EXPENSE_USER"]
PATH = Path(os.environ["EXPENSE_DB"])
if OWNER not in {"U1", "U2"}:
    raise RuntimeError("未知模拟身份")
raw = os.environ.pop("EXPENSE_GRANT", None)
try:
    GRANT = reviews.Grant.model_validate_json(raw) if raw is not None else None
except ValueError:
    raise RuntimeError("无效的宿主配置") from None


class ReviewServer(StrictMCP):
    async def call_tool(self, name, arguments):
        start = perf_counter()
        if name not in {t.name for t in await self.list_tools()}:
            audit.emit(PATH.parent, "mcp_rejected", entrypoint="mcp", actor_id=OWNER,
                       tool="unknown", authorization="denied", code="NOT_REGISTERED",
                       trace=uuid4().hex, duration_ms=audit.elapsed(start))
            raise ValueError("NOT_REGISTERED")
        key = "review_id" if name == "get_review_status" else "batch_id"
        try:
            if set(arguments or {}) != {key}:
                raise ValueError
            if key == "review_id":
                reviews.validate_review(arguments[key])
            else:
                claims.validate_batch(arguments[key])
        except ValueError:
            audit.emit(PATH.parent, "mcp_rejected", entrypoint="mcp", actor_id=OWNER, tool=name,
                       code="INVALID_ARGUMENT", authorization="invalid", trace=uuid4().hex,
                       duration_ms=audit.elapsed(start))
            raise ValueError("INVALID_ARGUMENT") from None
        try:
            return await super().call_tool(name, arguments)
        except Exception:
            audit.emit(PATH.parent, "mcp_rejected", entrypoint="mcp", actor_id=OWNER,
                       code="TOOL_ERROR", authorization="denied", trace=uuid4().hex,
                       tool=name, duration_ms=audit.elapsed(start))
            raise RuntimeError("INTERNAL_ERROR") from None


server = ReviewServer("expense", log_level="WARNING")


def audited(tool, action, *args):
    start = perf_counter()
    try:
        data = action(PATH, OWNER, *args)
    except sqlite3.OperationalError:
        data = reviews.result("DB_UNAVAILABLE")
    except Exception:
        data = reviews.result("INTERNAL_ERROR")
    return audit.mcp(PATH.parent, tool, OWNER, start, data, GRANT.request_id if GRANT else None)


if GRANT is None:
    @server.tool()
    def list_claims(batch_id: claims.Batch) -> dict[str, Any]:
        """列出本人批次的报销申请和金额（分）。"""
        return audited("list_claims", claims.list_claims, batch_id)

    @server.tool()
    def check_claims(batch_id: claims.Batch) -> dict[str, Any]:
        """只读核验本人批次的缺失材料、空凭证、疑似重复，返回材料、异常证据和版本。"""
        return audited("check_claims", reviews.preview, batch_id)

    @server.tool()
    def get_review_status(review_id: reviews.ReviewID) -> dict[str, Any]:
        """按完整复核编号精确查询本人的复核状态及历史异常。"""
        return audited("get_review_status", reviews.get_review_status, review_id)


@server.tool()
def create_review(batch_id: claims.Batch) -> dict[str, Any]:
    """提交本人批次的人工复核申请。仅限已取得独立终端确认的宿主进程。"""
    return audited("create_review", reviews.create_review, batch_id, GRANT)


if __name__ == "__main__":
    server.run(transport="stdio")
