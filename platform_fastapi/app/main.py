# -*- coding: utf-8 -*-
"""应用装配：中间件 -> 异常处理 -> 路由 -> 页面。

顺序是有讲究的：
    中间件（并发/限流）在外，异常处理在内 —— 否则 503 也会走一遍业务异常格式；
    路由按"认证 -> 对话 -> 数据面 -> 知识面 -> 管理面"注册，
    OpenAPI 里的分组顺序就是新人读代码的顺序。
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.api.routers import admin, auth, chat, dataset, knowledge
from app.core.config import SETTINGS
from app.core.concurrency import ConcurrencyGate
from app.core.csrf import CSRFGuard
from app.core.errors import install as install_errors
from app.core.security import client_ip

log = logging.getLogger("platform")

TAGS = [
    {"name": "认证", "description": "登录、会话、角色与权限"},
    {"name": "对话", "description": "问答（含 SSE 流式）、会话、写操作闸门"},
    {"name": "数据面", "description": "库列表、Excel 导入"},
    {"name": "知识面", "description": "沉淀 SQL、向量知识、自学习审批"},
    {"name": "管理面", "description": "审计、统计看板、常用查询"},
]


class BodyLimit(BaseHTTPMiddleware):
    """请求体上限：等价 server.py 的 MAX_BODY_BYTES（默认 2MB）。

    只看 Content-Length，不读 body —— 读 body 才判断上限，等于先把
    2GB 读进内存再拒绝。上传接口有独立上限，走白名单跳过。
    """

    def __init__(self, app, max_bytes: int):
        super().__init__(app)
        self.max = max_bytes

    async def dispatch(self, request: Request, call_next):
        if request.url.path.startswith("/api/import/"):
            return await call_next(request)
        cl = request.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > self.max:
            return JSONResponse(
                {"ok": False, "error": f"请求体过大（上限 {self.max // 1024 // 1024} MB）",
                 "code": "PAYLOAD_TOO_LARGE"},
                status_code=413)
        return await call_next(request)


class RequestID(BaseHTTPMiddleware):
    """给每条请求一个 id：日志、审计、前端报错截图能对上。"""

    async def dispatch(self, request: Request, call_next):
        rid = request.headers.get("X-Request-ID") or "r_" + uuid.uuid4().hex[:12]
        request.state.request_id = rid
        resp = await call_next(request)
        resp.headers["X-Request-ID"] = rid
        return resp


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动：数一遍真实端点并预热 Store（lifespan 是新写法，on_event 已废弃）。"""
    # 注意：FastAPI 0.16x 起 include_router 不再摊平子路由（多一层
    # _IncludedRouter，没有 .path 属性），所以不能遍历 app.routes 数路由。
    # 用 openapi() 才是真实端点表（也正是 §4 里记的那条坑）。
    try:
        n_paths = len(app.openapi().get("paths", {}))
    except Exception:  # noqa: BLE001  schema 生成失败不该阻止启动
        n_paths = len(app.routes)
    log.info("paths=%d streams=%d workers=%d backend=%s",
             n_paths, SETTINGS.max_streams, SETTINGS.max_workers,
             SETTINGS.chat_backend)
    # 预热：第一次请求才建 Store 会把首屏拖慢 200ms 以上。
    # deps.store() 会 import 旧 server（建库/种子用户），放线程里别阻塞启动。
    from app.api import deps
    await asyncio.to_thread(deps.store)
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="ChatBI Platform API",
        version="2.0.1",
        description="由 http.server（42 路由）迁移到 FastAPI 的传输层；"
                    "领域逻辑仍在 platform_app/ 与 plugins/，未改写。",
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
        openapi_tags=TAGS,
        lifespan=lifespan,
    )

    app.add_middleware(ConcurrencyGate, max_concurrent=SETTINGS.max_workers)
    app.add_middleware(BodyLimit, max_bytes=SETTINGS.max_body_bytes)
    # 同源校验要在业务之前；放在 RequestID 之前，让 403 也带 X-Request-ID
    app.add_middleware(CSRFGuard)
    app.add_middleware(RequestID)

    install_errors(app)

    app.include_router(auth.router)
    app.include_router(chat.router)
    app.include_router(dataset.router)
    app.include_router(knowledge.router)
    app.include_router(admin.router)

    # ---------------- 页面 ----------------
    @app.get("/", include_in_schema=False)
    def index():
        if not os.path.exists(SETTINGS.index_html):
            return JSONResponse({"ok": False, "error": "index.html 缺失"}, 404)
        return FileResponse(SETTINGS.index_html, media_type="text/html; charset=utf-8")

    @app.get("/quick", include_in_schema=False)
    def quick(request: Request, role: str = "boss"):
        """书签式快捷登录：只把"点角色"变成可收藏链接，鉴权模型不变。

        旧服务在 2026-11-21 平台审查 S-03 加了四道检查（回环、Host 白名单、
        反代头、Sec-Fetch-Site）。这里必须复用同一个 demo_host_ok：
        否则本机任意页面用 <a href="/quick?role=boss"> 就能做登录 CSRF。
        """
        from platform_app import auth as authmod
        from platform_app.server import ROLE_USERS, demo_host_ok
        from app.api import deps

        if not SETTINGS.demo_login:
            return RedirectResponse("/?login=1")
        ok, why = demo_host_ok(request.headers, client_ip(request))
        if not ok:
            log.warning("quick login rejected: %s", why)
            return RedirectResponse("/?login=1")
        uid = ROLE_USERS.get((role or "").strip().lower())
        user = deps.store().get_user(uid) if uid else None
        if not user:
            return RedirectResponse("/?login=1")
        token = deps.store().create_web_session(user["id"])
        # 旧服务 /quick 也会留一条 login_demo 审计；迁移后不能少
        deps.store().add_audit(None, "-", "login_demo",
                               {"user_id": user["id"], "role": user.get("role")},
                               True, "书签快捷登录", 0, user=user)
        resp = RedirectResponse("/")
        resp.set_cookie(authmod.COOKIE_NAME, token, max_age=authmod.SESSION_TTL,
                        path="/", httponly=True, samesite="strict",
                        secure=authmod.cookie_secure())
        return resp

    return app


app = create_app()
