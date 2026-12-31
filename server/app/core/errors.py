"""统一的出错返回：一律 JSON ``{"code": "...", "message": "..."}``。

- 业务规则不满足：``raise ApiError.rule("USERNAME_TAKEN", "账号已存在")`` → 422
- 没权限：``raise ApiError.forbidden("FORBIDDEN", "...")`` → 403
- 找不到：``raise ApiError.not_found("DOC_NOT_FOUND", "...")`` → 404
- 还没做的：``raise ApiError.not_ready("这个功能还没接上")`` → 501
- 多带几个字段：``ApiError(401, "SIGNUP_PENDING", "...", signup={...})``
- 请求内容对不上（缺字段、类型错）→ 422 ``VALIDATION_ERROR``
- 数据库里撞了唯一（两个人同时建同名的东西，先查那一步都没查到）→ 409 ``CONFLICT``；太长、太大存不下 → 422
- 没料到的错 → 500 ``INTERNAL_ERROR``，细节只进日志
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DataError, IntegrityError, OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("rtqen.errors")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail

    def body(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.detail}

    # 老系统的 DomainRuleException
    @classmethod
    def rule(cls, code: str, message: str, **detail: Any) -> "ApiError":
        return cls(422, code, message, **detail)

    # 老系统的 ForbiddenException
    @classmethod
    def forbidden(cls, code: str = "FORBIDDEN", message: str = "你的角色没有这项功能的权限。本次请求已被记录。",
                  **detail: Any) -> "ApiError":
        return cls(403, code, message, **detail)

    @classmethod
    def not_found(cls, code: str = "NOT_FOUND", message: str = "没有找到", **detail: Any) -> "ApiError":
        return cls(404, code, message, **detail)

    @classmethod
    def unauthorized(cls, code: str = "SESSION_EXPIRED", message: str = "会话已失效，请重新登录",
                     **detail: Any) -> "ApiError":
        return cls(401, code, message, **detail)

    @classmethod
    def not_ready(cls, message: str = "这个功能还没接上", code: str = "NOT_IMPLEMENTED", **detail: Any) -> "ApiError":
        return cls(501, code, message, **detail)


_FIELD_WORDS = {
    "missing": "没填",
    "string_type": "要是文字",
    "int_parsing": "要是整数",
    "int_type": "要是整数",
    "float_parsing": "要是数字",
    "bool_parsing": "要是 true 或 false",
    "uuid_parsing": "编号格式不对",
    "uuid_type": "编号格式不对",
    "json_invalid": "不是合法的 JSON",
    "datetime_parsing": "时间格式不对",
    "datetime_from_date_parsing": "时间格式不对",
    "list_type": "要是列表",
    "enum": "取值不在允许的范围里",
    "literal_error": "取值不在允许的范围里",
}


def _validation_message(errors: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for e in errors[:5]:
        loc = [str(x) for x in e.get("loc", ()) if x not in ("body", "query", "path", "header")]
        name = ".".join(loc) or "请求内容"
        parts.append(f"{name} {_FIELD_WORDS.get(e.get('type', ''), '不对')}")
    return "请求内容不对：" + "；".join(parts) if parts else "请求内容不对"


_STATUS_CODES = {400: "BAD_REQUEST", 401: "SESSION_EXPIRED", 403: "FORBIDDEN", 404: "NOT_FOUND",
                 405: "METHOD_NOT_ALLOWED", 413: "TOO_LARGE", 415: "UNSUPPORTED_MEDIA_TYPE"}
_STATUS_WORDS = {400: "请求不对", 401: "会话已失效，请重新登录", 403: "没有权限", 404: "没有这个地址",
                 405: "这个地址不支持这种请求", 413: "内容太大了", 415: "不支持的内容类型"}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content=jsonable_encoder(exc.body()))

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={
            "code": "VALIDATION_ERROR", "message": _validation_message(list(exc.errors()))})

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _STATUS_CODES.get(exc.status_code, f"HTTP_{exc.status_code}")
        message = _STATUS_WORDS.get(exc.status_code) or (exc.detail if isinstance(exc.detail, str) else "请求失败")
        return JSONResponse(status_code=exc.status_code, content={"code": code, "message": message},
                            headers=getattr(exc, "headers", None))

    # 下面两种在 SQLite 上几乎碰不到，PostgreSQL 上会有。业务代码自己接住了的不会到这里
    @app.exception_handler(IntegrityError)
    async def _integrity(request: Request, exc: IntegrityError) -> JSONResponse:
        if getattr(exc.orig, "sqlstate", None) != "23505" and "UNIQUE" not in str(exc.orig):
            return await _unexpected(request, exc)       # 外键、非空这类是代码的毛病，照旧报 500
        log.warning("撞了唯一 %s %s：%s", request.method, request.url.path, exc.orig)
        return JSONResponse(status_code=409, content={
            "code": "CONFLICT", "message": "刚刚已经有一条同样的存进去了，请刷新后再看看。"})

    @app.exception_handler(OperationalError)
    async def _operational(request: Request, exc: OperationalError) -> JSONResponse:
        if (getattr(exc.orig, "sqlstate", None) or "").startswith("54"):     # 建了索引的列，内容长过索引放得下的
            return await _data(request, exc)
        return await _unexpected(request, exc)

    @app.exception_handler(DataError)
    async def _data(request: Request, exc: DataError | OperationalError) -> JSONResponse:
        log.error("数据库存不下 %s %s：%s", request.method, request.url.path, exc.orig)
        return JSONResponse(status_code=422, content={
            "code": "VALIDATION_ERROR", "message": "有一项内容太长，或者数字太大，存不下。请改短一点再试。"})

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.exception("未处理异常 %s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse(status_code=500, content={"code": "INTERNAL_ERROR", "message": "服务内部错误"})
