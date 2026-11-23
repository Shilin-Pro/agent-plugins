# -*- coding: utf-8 -*-
"""认证路由：登录 / 登出 / 当前身份 / 账号列表 / 改密 / 探活。

对应 server.py:2603-2670（do_POST 的公开路由）+ 2448-2490（GET 的公开段）。
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Request, Response

from app.api import deps
from app.core.config import SETTINGS
from app.core.errors import AppError, Forbidden, TooManyRequests, Unauthorized
from app.core.security import CurrentUser, client_ip
from app.schemas.auth import (DemoLoginIn, HealthOut, LoginIn, LoginOut,
                              PasswordIn, RoleOut, UserBrief)
from platform_app import auth as authmod
from platform_app import rbac as rbacmod

router = APIRouter(prefix="/api", tags=["认证"])


def _audit(action: str, extra: dict, ok_: bool, detail: str, user: dict | None):
    deps.store().add_audit(None, "-", action, extra, ok_, detail, 0, user=user)


@router.post("/login", response_model=LoginOut, summary="账号口令登录")
def login(body: LoginIn, request: Request, response: Response):
    uid, ip = body.user_id, client_ip(request)
    # 反爆破按「账号+IP」+「IP」双维度计数：锁的是攻击者，不连累换 IP 的本人
    keys = (f"uip:{uid}|{ip}", f"ip:{ip}")
    thr = deps.throttle()
    blocked, wait = thr.blocked(keys)
    if blocked:
        _audit("login_blocked", {"user_id": uid}, False, f"限速中，剩余 {wait}s",
               {"id": uid})
        raise TooManyRequests(f"尝试过于频繁，请 {wait} 秒后再试",
                              headers={"Retry-After": str(wait)},
                              retry_after=wait)

    user = deps.store().verify_login(uid, body.password)
    if not user:
        locked = thr.fail(keys)
        _audit("login_failed", {"user_id": uid}, False, "账号或口令错误", {"id": uid})
        if locked:
            raise TooManyRequests(
                f"连续失败 {authmod.LOGIN_MAX_FAILS} 次，账号已锁定 "
                f"{authmod.LOGIN_LOCK_S} 秒")
        raise Unauthorized("账号或口令错误", status=401)

    thr.reset(keys)
    token = deps.store().create_web_session(user["id"])
    _audit("login", {"user_id": user["id"]}, True, f"角色 {user.get('role')}", user)
    # 不用 authmod.cookie_header 的原始字符串，但取值必须同源，避免两套 TTL
    response.set_cookie(
        authmod.COOKIE_NAME, token, max_age=authmod.SESSION_TTL, path="/",
        httponly=True, samesite="strict", secure=authmod.cookie_secure())
    return {"ok": True, "user": user, "perm": rbacmod.view(user.get("role"))}


@router.post("/login/demo", response_model=LoginOut, summary="本机演示快捷登录")
def login_demo(body: DemoLoginIn, request: Request, response: Response):
    from platform_app.server import ROLE_USERS, demo_host_ok  # 复用现有白名单

    if not SETTINGS.demo_login:
        raise Forbidden("演示登录已关闭")
    # 注意：必须传 request.headers（大小写不敏感），不能 dict(...)。
    # Starlette 的 Headers 转 dict 后 key 全小写，demo_host_ok 读 "Host"
    # 会永远拿不到 → 所有演示登录都被判成"Host 不在白名单"（实测 100% 403）。
    ok_host, why = demo_host_ok(request.headers, client_ip(request))
    if not ok_host:
        raise Forbidden(f"演示登录不可用：{why}")
    role = (body.role or "").strip().lower()
    uid = (body.user_id or "").strip() or ROLE_USERS.get(role)
    user = deps.store().get_user(uid) if uid else None
    if not user:
        raise AppError("角色或账号不存在", status=404)
    token = deps.store().create_web_session(user["id"])
    _audit("login_demo", {"user_id": user["id"], "role": user.get("role")},
           True, "书签快捷登录", user)
    response.set_cookie(
        authmod.COOKIE_NAME, token, max_age=authmod.SESSION_TTL, path="/",
        httponly=True, samesite="strict", secure=authmod.cookie_secure())
    return {"ok": True, "user": user, "perm": rbacmod.view(user.get("role")),
            "demo": True}


@router.post("/logout", summary="登出")
def logout(request: Request, response: Response):
    token = request.cookies.get(authmod.COOKIE_NAME)
    if token:
        deps.store().delete_web_session(token)
    response.delete_cookie(authmod.COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/users", summary="登录页账号列表（最小字段）")
def list_users():
    # 只给"选谁"的最小字段：曾经返回 id/name/dept/role，等于把组织架构给访客
    return {"users": [{"id": u.get("id"), "name": u.get("name")}
                      for u in deps.store().list_users()]}


@router.get("/role", response_model=RoleOut, summary="当前身份与权限")
def role(user: CurrentUser):
    return {"ok": True, "user": user, "perm": rbacmod.view(user.get("role"))}


@router.get("/health", response_model=HealthOut, summary="探活（不需要登录）")
def health():
    from orchestrator import llm as ollm
    from orchestrator import paths as opaths
    from orchestrator import registry as oreg
    from platform_app import gate as gatemod

    mans, probs = oreg.load(opaths.PLUGINS_ROOT)
    return {"ok": True, "plugins": sorted(mans), "problems": probs,
            "write_plugins": sorted(gatemod.WRITE_PLUGINS),
            "llm": ollm.breaker_status()}


@router.post("/password", summary="自助改密")
def change_password(body: PasswordIn, user: CurrentUser):
    # 前端会带 confirm（index.html:612），旧接口也做一致性校验。
    # PasswordIn 是 extra="forbid"，漏声明 confirm 会让真实页面 100% 400。
    if body.confirm is not None and body.confirm != body.new_password:
        raise AppError("两次输入的口令不一致")
    ok_pwd, why = authmod.check_new_password(body.new_password)
    if not ok_pwd:
        raise AppError(why)
    if authmod.is_weak_password(body.new_password):
        raise AppError("口令过于常见，请换一个")
    # 旧语义：显式传了旧口令才校验；demo 登录的用户没有旧口令也能设置。
    # 迁移期必须保住，否则演示账号永远改不了密。
    if body.old_password and not deps.store().verify_login(
            user["id"], body.old_password):
        raise AppError("原口令不正确", status=401)
    deps.store().set_password(user["id"], body.new_password)
    deps.store().delete_user_web_sessions(user["id"])
    _audit("password_change", {}, True, "", user)
    return {"ok": True, "relogin": True}
