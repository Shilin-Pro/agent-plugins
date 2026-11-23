# -*- coding: utf-8 -*-
"""鉴权：身份只来自服务端会话，绝不来自请求体。

现状（platform_app/auth.py）：登录发 HttpOnly + SameSite=Strict 的 Cookie，
服务端存 token→user。迁移到 FastAPI 只换"怎么拿到 cookie"，不换模型：
    请求体里的 user_id 一律忽略 —— 这条以前被绕过一次（本地审计 P0 #1）。

用 Depends 之后，权限从"每个 handler 自己记得检查"变成"签名里写着要"，
漏写的路由会直接 422/401，而不是静默放行。
"""
from __future__ import annotations

from typing import Annotated, Callable

from fastapi import Depends, Request

from app.api import deps
from app.core.errors import Forbidden, Unauthorized
from platform_app import auth as authmod
from platform_app import rbac as rbacmod


def client_ip(request: Request) -> str:
    """直连来源 IP。与旧 server.py 一致：不信任 X-Forwarded-For。

    若前面有 nginx，需要先显式配置信任链再改这里；否则限速可被伪造头绕过。
    """
    return (request.client.host if request.client else "") or "-"


def get_current_user(request: Request) -> dict:
    token = request.cookies.get(authmod.COOKIE_NAME)
    if not token:
        raise Unauthorized()
    user = deps.store().get_web_session(token)
    if not user:
        raise Unauthorized()
    return user


CurrentUser = Annotated[dict, Depends(get_current_user)]


def require_roles(*roles: str) -> Callable[..., dict]:
    """角色白名单。用于 boss/ops 这类管理动作（等价 server.py 里的就地判断）。"""

    def _dep(user: CurrentUser) -> dict:
        if user.get("role") not in roles:
            raise Forbidden("当前角色无权执行该操作")
        return user

    return _dep


def require_page(page: str) -> Callable[..., dict]:
    """页面级权限，等价 server.py:2418 的 _allowed_page()。

    保留同一个判据（rbac.allowed_pages），只是从"路径前缀匹配"提前到
    "路由声明"——路径改名时不会再出现前缀漏配。
    """

    def _dep(user: CurrentUser) -> dict:
        if page not in rbacmod.allowed_pages(user.get("role")):
            raise Forbidden("当前角色无权访问该页面")
        return user

    return _dep


def assert_session_access(sid: str, user: dict) -> None:
    """会话归属校验，等价 server.py:2412 _can_access_session()。

    升级前的老会话没有 user_id，按原逻辑只允许 boss 查看。
    """
    owner = deps.store().session_owner(sid)
    if owner is None:
        if user.get("role") != "boss":
            raise Forbidden("无权访问该会话")
        return
    if owner != user.get("id"):
        raise Forbidden("无权访问该会话")
