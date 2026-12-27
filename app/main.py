"""管理服务。用 uvicorn app.main:create_app --factory 在回环地址启动。"""
import sqlite3
from time import perf_counter
from uuid import uuid4
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Form, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordBearer
from starlette.exceptions import HTTPException
from starlette.concurrency import run_in_threadpool

from app import api_models as model
from app import audit, auth, database, materials, reviews, workflow
from app.auth import Actor, Problem
from app.tools.claim_status import ClaimID

PREFIX = "/api/v1"
bearer = OAuth2PasswordBearer(tokenUrl=PREFIX + "/auth/login", auto_error=False)
MESSAGES = {
    "INVALID_LOGIN": "登录失败，请检查凭据或联系管理员",
    "INVALID_TOKEN": "需要有效的登录凭据",
    "FORBIDDEN": "当前角色无权执行此操作",
    "NOT_FOUND": "当前范围内未找到该资源",
    "INVALID_ARGUMENT": "请求参数无效",
    "INVALID_DECISION": "处理意见或操作无效",
    "ALREADY_PROCESSED": "该复核已处理，请查询原结果",
    "VERSION_CONFLICT": "版本冲突，请重新查询",
    "MATERIAL_CHANGED": "材料已变化，只可退回",
    "RULE_CHANGED": "核验规则已变化，只可退回",
    "DB_BUSY": "数据库繁忙，请稍后再试",
    "DB_UNAVAILABLE": "服务暂不可用",
    "UNKNOWN": "提交结果未知，请查询原记录",
    "INTERNAL_ERROR": "服务内部异常",
    "HTTP_ERROR": "请求失败",
}


def error(status, code):
    audit.annotate(code=code, error_type=code)
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    return JSONResponse({"code": code, "message": MESSAGES[code]}, status_code=status, headers=headers)


def create_app(path: Path = database.SERVICE_DB, secret: bytes | None = None):
    if secret is None:
        try:
            secret = (path.parent / "jwt.key").read_bytes()
        except OSError:
            raise RuntimeError("缺少服务签名密钥，请先初始化") from None
    if len(secret) < 32 or len(set(secret)) < 12:
        raise RuntimeError("签名密钥不满足要求")
    app = FastAPI(title="模拟报销复核", version="5", debug=False,
                  description="员工管理本人材料。财务处理授权范围内的复核。请通过 Authorize 登录。",
                  responses={s: {"model": model.Error} for s in (400, 401, 403, 404, 409, 422, 500, 503)})

    @app.middleware("http")
    async def safe_errors(request, call_next):
        start = perf_counter()
        fields = {"request_id": uuid4().hex, "entrypoint": "http", "method": request.method}
        token = audit.context.set(fields)
        try:
            try:
                response = await call_next(request)
            except Exception:
                response = error(500, "INTERNAL_ERROR")
            status = response.status_code
            route = getattr(request.scope.get("route"), "path", None)
            fields.setdefault("code", "OK" if status < 400 else "HTTP_ERROR")
            authorization = ("denied" if status in (401, 403, 404) else
                             "allowed" if "actor_id" in fields else "public")
            response.headers["X-Request-ID"] = fields["request_id"]
            written = await run_in_threadpool(
                audit.emit, path.parent, "http_request", **fields, route=route, http_status=status,
                authorization=authorization, duration_ms=audit.elapsed(start))
            if not written:
                response.headers["X-Audit-Warning"] = "unavailable"
            return response
        finally:
            audit.context.reset(token)

    @app.exception_handler(Problem)
    async def business_error(request, exc):
        return error(exc.status, exc.code)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return error(422, "INVALID_ARGUMENT")

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return error(exc.status_code, "HTTP_ERROR")

    @app.exception_handler(database.WriteBusy)
    async def busy(request, exc):
        return error(503, "DB_BUSY")

    @app.exception_handler(database.CommitUnknown)
    async def unknown(request, exc):
        return error(503, "UNKNOWN")

    @app.exception_handler(sqlite3.OperationalError)
    async def unavailable(request, exc):
        return error(503, "DB_UNAVAILABLE")

    def current(token: str | None = Depends(bearer)):
        subject = auth.subject(secret, token or "")
        with database.connection(path) as db:
            actor = auth.active(db, subject)
        audit.annotate(actor_id=actor.account_id, actor_role=actor.role)
        return actor

    def employee(actor: Actor = Depends(current)):
        if actor.role != "EMPLOYEE":
            raise Problem(403, "FORBIDDEN")
        return actor

    def finance(actor: Actor = Depends(current)):
        if actor.role != "FINANCE":
            raise Problem(403, "FORBIDDEN")
        return actor

    @app.get("/health", summary="服务与数据库健康检查（公开）")
    def health():
        with database.connection(path) as db:
            db.execute("SELECT account_id FROM accounts LIMIT 1")
        return {"status": "ok"}

    @app.post(PREFIX+"/auth/login", summary="模拟账户登录（公开）")
    def login(response: Response, form: Annotated[model.Login, Form()]) -> model.Token:
        token = auth.login(path, secret, form.username, form.password.get_secret_value())
        audit.annotate(actor_id=form.username, code="LOGIN_OK")
        response.headers["Cache-Control"] = "no-store"
        return model.Token(access_token=token, expires_in=auth.TTL)

    @app.get(PREFIX+"/auth/me", summary="已登录账户及当前角色")
    def me(actor: Actor = Depends(current)) -> Actor:
        return actor

    @app.get(PREFIX+"/batches", summary="员工查看本人批次，含空批次")
    def batches(actor: Actor = Depends(employee)) -> list[str]:
        return workflow.batches(path, actor)

    @app.get(PREFIX+"/claims", summary="员工查看本人材料，财务查看授权复核相关材料")
    def claims(page: Annotated[model.Page, Query()], actor: Actor = Depends(current)) -> list[model.Claim]:
        return workflow.list_claims(path, actor, page.batch_id, page.limit, page.offset)

    def find_claim(actor, claim_id):
        found = workflow.list_claims(path, actor, claim_id=claim_id)
        if not found:
            raise Problem(404, "NOT_FOUND")
        return found[0]

    @app.get(PREFIX+"/claims/{claim_id}", summary="员工或财务在可见范围内查材料")
    def claim(claim_id: ClaimID, actor: Actor = Depends(current)) -> model.Claim:
        return find_claim(actor, claim_id)

    @app.patch(PREFIX+"/claims/{claim_id}", summary="员工修改本人材料，传材料版本")
    def edit(claim_id: ClaimID, body: model.Patch, actor: Actor = Depends(employee)) -> model.EditResult:
        row = find_claim(actor, claim_id)
        patch = body.model_dump(exclude_unset=True, exclude={"expected_version"})
        outcome = materials.update_claim(
            path, actor.account_id, row["batch_id"], claim_id, body.expected_version, patch,
            authorize=lambda db: auth.active(db, actor.account_id, "EMPLOYEE"))
        if not outcome["ok"]:
            code = outcome.get("reason", outcome["code"])
            status = {"NOT_FOUND": 404, "INVALID_ARGUMENT": 422, "VERSION_CONFLICT": 409,
                      "DB_BUSY": 503, "DB_UNAVAILABLE": 503, "UNKNOWN": 503}.get(code, 500)
            raise Problem(status, code)
        audit.annotate(code=outcome["code"], claim_id=claim_id)
        return model.EditResult(**outcome)

    @app.get(PREFIX+"/reviews", summary="员工查本人复核，财务按授权范围查复核")
    def records(page: Annotated[model.ReviewPage, Query()],
                actor: Actor = Depends(current)) -> list[model.Summary]:
        return workflow.list_reviews(path, actor, page.batch_id, page.status, page.limit, page.offset)

    @app.get(PREFIX+"/reviews/{review_id}", summary="员工或财务查看范围内的历史证据、当前材料与处理结果")
    def detail(review_id: reviews.ReviewID, actor: Actor = Depends(current)) -> model.Detail:
        return workflow.detail(path, actor, review_id)

    @app.post(PREFIX+"/reviews/{review_id}/approve", summary="授权财务完成人工复核，传复核版本，不涉及付款")
    def approve(review_id: reviews.ReviewID, body: model.Approve,
                actor: Actor = Depends(finance)) -> model.Detail:
        result = workflow.decide(path, actor, review_id, body.expected_version, "REVIEWED", body.comment or "")
        audit.annotate(code="REVIEWED", review_id=review_id)
        return result

    @app.post(PREFIX+"/reviews/{review_id}/return", summary="授权财务填写原因并退回，允许依据已过期")
    def send_back(review_id: reviews.ReviewID, body: model.Return,
                  actor: Actor = Depends(finance)) -> model.Detail:
        result = workflow.decide(path, actor, review_id, body.expected_version, "RETURNED", body.comment)
        audit.annotate(code="RETURNED", review_id=review_id)
        return result

    return app
