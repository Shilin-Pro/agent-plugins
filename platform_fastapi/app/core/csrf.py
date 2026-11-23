# -*- coding: utf-8 -*-
"""同源校验（CSRF 兜底），复刻 server.py 的 Handler._cross_site()。

为什么迁移后还要保留：
    HttpOnly + SameSite=Strict 已经挡住大多数跨站表单，但它对"同站子域"
    无效，部分旧浏览器也不认。旧服务在 do_POST/do_DELETE 第一步就检查
    Origin/Referer，迁移到 FastAPI 不能把这道防线丢了。

判定与旧实现一致：
    - 没有 Origin/Referer 的脚本请求放行（内网 CLI；鉴权仍靠服务端会话）；
    - `Origin: null`（沙箱 iframe）拒绝；
    - Origin 的 netloc 必须与 Host **完全相等**（含端口）；
    - scheme 只允许 http/https。
额外加一条 Sec-Fetch-Site：跨站直接拒绝（浏览器不支持 Origin 时的兜底）。
"""
from __future__ import annotations

from urllib.parse import urlparse

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class CSRFGuard(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method.upper() in _UNSAFE and _is_cross_site(request):
            return JSONResponse(
                {"ok": False, "error": "跨站请求被拒绝", "code": "CROSS_SITE"},
                status_code=403)
        return await call_next(request)


def _is_cross_site(request: Request) -> bool:
    # 先看浏览器主动标注的 Sec-Fetch-Site（没有 Origin 时也能用）
    if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
        return True

    origin = (request.headers.get("origin")
              or request.headers.get("referer") or "").strip()
    if not origin:
        return False
    try:
        parsed = urlparse(origin)
    except Exception:  # noqa: BLE001  解析失败按不可信处理
        return True
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return True
    netloc = (parsed.netloc or "").strip().lower()
    if not netloc:
        # Origin: null / file:// 之类
        return True
    host = (request.headers.get("host") or "").strip().lower()
    return netloc != host
