# -*- coding: utf-8 -*-
"""登录与会话：角色只从服务端会话取，绝不从请求体取。

为什么必须有这一层
------------------
改造前 `/api/chat` 直接读 `body["user_id"]`，任何人构造一个请求就能当 boss，
RBAC 形同虚设。现在：

    POST /api/login  → 校验口令 → 发 HttpOnly Cookie（随机 token）
    其它 /api/*      → 服务端用 token 查会话 → 拿到 user → 拿到 role
    请求体里的 user_id 一律忽略

口令用 PBKDF2-HMAC-SHA256 + 每用户随机盐，不存明文。
真实部署应替换为 SSO（OIDC / 企业微信 / LDAP），这一层只负责把「无鉴权」
补成「有鉴权」，并让后续接 SSO 时有统一的会话出口。
"""
import hashlib
import hmac
import os
import secrets

COOKIE_NAME = "agent_sid"
SESSION_TTL = 12 * 3600
_ITERATIONS = 200_000
_ALGO = "pbkdf2_sha256"


def default_password():
    """首次建库时的演示口令。部署前用 PLATFORM_DEFAULT_PASSWORD 覆盖。"""
    return os.environ.get("PLATFORM_DEFAULT_PASSWORD") or "demo1234"


def hash_password(password, salt=None, iterations=_ITERATIONS):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"),
                             salt, iterations)
    return "%s$%d$%s$%s" % (_ALGO, iterations, salt.hex(), dk.hex())


def verify_password(password, stored):
    """常量时间比较，避免时序侧信道。任何解析失败都当验证失败。"""
    try:
        algo, iters, salt_hex, hash_hex = (stored or "").split("$")
        if algo != _ALGO:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"),
                                 bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:  # noqa: BLE001
        return False


def new_token():
    return secrets.token_urlsafe(32)


def cookie_header(token, max_age=SESSION_TTL):
    """HttpOnly + SameSite=Strict：JS 读不到，跨站请求带不上。"""
    return ("%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d"
            % (COOKIE_NAME, token, int(max_age)))


def clear_cookie_header():
    return "%s=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0" % COOKIE_NAME
