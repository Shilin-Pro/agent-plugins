# -*- coding: utf-8 -*-
"""异常体系 + 全局处理器。

要点：把 FastAPI 默认的 422 改回 400。
现有前端只处理 400/401/403/404/429/500，Pydantic 校验失败默认返回
`422 {"detail":[{...}]}`，前端会走进"未知错误"分支。迁移期必须保持线格式。
"""
from __future__ import annotations

import logging
import traceback

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("platform.errors")


class AppError(Exception):
    """业务异常：带 HTTP 状态码 + 前端能直接展示的中文文案。"""

    status = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, *, status: int | None = None,
                 code: str | None = None, headers: dict | None = None, **extra):
        super().__init__(message)
        self.message = message
        self.status = status or self.status
        self.code = code or self.code
        self.headers = headers or {}
        self.extra = extra


class Unauthorized(AppError):
    status, code = 401, "UNAUTHORIZED"

    def __init__(self, message: str = "未登录或会话已过期", **kw):
        super().__init__(message, login_required=True, **kw)


class Forbidden(AppError):
    status, code = 403, "FORBIDDEN"


class NotFound(AppError):
    status, code = 404, "NOT_FOUND"


class Conflict(AppError):
    status, code = 409, "CONFLICT"


class TooManyRequests(AppError):
    status, code = 429, "TOO_MANY_REQUESTS"


def install(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError):
        body = {"ok": False, "error": exc.message, "code": exc.code, **exc.extra}
        return JSONResponse(body, status_code=exc.status,
                            headers=exc.headers or None)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        # 422 -> 400，字段路径压成一句话，避免把 Pydantic 原始结构漏给前端
        parts = []
        for e in exc.errors():
            loc = ".".join(str(x) for x in e.get("loc", ()) if x != "body")
            parts.append(f"{loc}: {e.get('msg', '')}" if loc else e.get("msg", ""))
        return JSONResponse(
            {"ok": False, "error": "请求参数不合法：" + "；".join(parts[:3]),
             "code": "BAD_PARAMS", "detail": parts[:10]},
            status_code=400)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException):
        return JSONResponse({"ok": False, "error": str(exc.detail),
                             "code": f"HTTP_{exc.status_code}"},
                            status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        # 与 server.py 的 _internal_error 等价：日志留全栈，响应只给一句话
        log.error("500 %s %s\n%s", request.method, request.url.path,
                  "".join(traceback.format_exception(exc)))
        return JSONResponse(
            {"ok": False, "error": "内部错误", "code": "INTERNAL",
             "where": f"{request.method} {request.url.path}"},
            status_code=500)
