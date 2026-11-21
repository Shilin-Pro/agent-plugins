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

口令来源（按优先级）
--------------------
1. 环境变量 `PLATFORM_DEFAULT_PASSWORD`
2. `agent-plugins/.env` 里的同名项
3. 都没有 -> **随机生成**，写进 `data/platform/initial_password.txt`

为什么不再用固定的 `demo1234`：那是公开的默认值，配合"登录无失败限制"
等于把 boss 账号（有写权限）挂在公网上。审计 #2 就是这么判的 P0。
"""
import hashlib
import hmac
import os
import secrets
import threading
import time

COOKIE_NAME = "agent_sid"
SESSION_TTL = 12 * 3600
_ITERATIONS = 200_000
_ALGO = "pbkdf2_sha256"

_AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV_FILE = os.path.join(_AGENT_ROOT, ".env")

# 登录限速：同一账号 / 同一来源 IP，在窗口期内失败到上限就锁一段时间。
# 口令不再有公开默认值之后，这层拦的是撞库与暴力枚举。
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_S = 300
LOGIN_LOCK_S = 300

# 这些值出现在配置里要显式告警（审计点名的弱口令）
_WEAK_PASSWORDS = {"demo1234", "123456", "password", "admin", "changeme",
                   "change-me", "root", "test1234"}


def read_dotenv(path=None):
    """读 .env（只补缺、不覆盖已是环境变量的值）。"""
    out = {}
    p = path or ENV_FILE
    try:
        with open(p, encoding="utf-8-sig", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                elif ":" in line:
                    k, v = line.split(":", 1)
                else:
                    continue
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _env_value(name):
    """环境变量优先，其次 .env。"""
    if os.environ.get(name):
        return os.environ[name]
    return read_dotenv().get(name) or ""


def default_password():
    """配置里指定的默认口令；没配返回 None（不代表空口令）。"""
    return (_env_value("PLATFORM_DEFAULT_PASSWORD") or "").strip() or None


MIN_PASSWORD_LEN = 6


def check_new_password(pwd):
    """自助改密的最小规则：只要求长度，不搞大小写/符号组合。

    为什么放宽：这是内网调度平台，不是对外账户体系；口令长度是防爆破
    的主要收益，复杂度过高反而逼用户写便签。返回 (ok, 错误信息)。
    """
    v = (pwd or "").strip()
    if len(v) < MIN_PASSWORD_LEN:
        return False, "口令至少 %d 位" % MIN_PASSWORD_LEN
    if len(v) > 128:
        return False, "口令太长（≤128 位）"
    return True, ""


def is_weak_password(pwd):
    return (pwd or "").strip().lower() in _WEAK_PASSWORDS


def initial_password(data_dir):
    """首次建库用的口令。返回 (password, source)。

    source: env / file / generated
    - env      -> 运维显式配置，最理想
    - file     -> 上次随机生成的，沿用（否则每次重启都换口令，登录不上）
    - generated-> 第一次启动，随机生成并落盘
    """
    configured = default_password()
    if configured:
        return configured, "env"

    p = os.path.join(data_dir, "initial_password.txt")
    try:
        with open(p, encoding="utf-8") as f:
            v = f.read().strip()
        if v:
            return v, "file"
    except OSError:
        pass

    pwd = secrets.token_urlsafe(12)
    try:
        os.makedirs(data_dir, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(pwd + "\n")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    except OSError:
        pass
    return pwd, "generated"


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


def cookie_secure():
    """反代到 HTTPS 域名时必须开；本机 HTTP 调试默认关闭。"""
    return (_env_value("PLATFORM_COOKIE_SECURE") or "").strip().lower() in (
        "1", "true", "yes", "on")


def cookie_header(token, max_age=SESSION_TTL):
    """HttpOnly + SameSite=Strict：JS 读不到，跨站请求带不上。"""
    tail = "; Secure" if cookie_secure() else ""
    return ("%s=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d%s"
            % (COOKIE_NAME, token, int(max_age), tail))


def clear_cookie_header():
    tail = "; Secure" if cookie_secure() else ""
    return "%s=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0%s" % (COOKIE_NAME, tail)


class LoginThrottle(object):
    """登录失败限速（进程内）。

    为什么放在 auth 而不是 server：口令校验的唯一入口应该自带反爆破，
    换一个 HTTP 框架也不会漏掉。多实例部署时要换 Redis，和 gate 一样。
    """

    def __init__(self, max_fails=LOGIN_MAX_FAILS, window_s=LOGIN_WINDOW_S,
                 lock_s=LOGIN_LOCK_S):
        self.max_fails = max(1, int(max_fails))
        self.window_s = max(1, int(window_s))
        self.lock_s = max(1, int(lock_s))
        self._fails = {}     # key -> [ts, ...]
        self._locked = {}    # key -> until_ts
        self._lock = threading.Lock()

    def _prune(self, key, now):
        ts = self._fails.get(key) or []
        ts = [t for t in ts if now - t <= self.window_s]
        if ts:
            self._fails[key] = ts
        else:
            self._fails.pop(key, None)
        until = self._locked.get(key)
        if until is not None and until <= now:
            self._locked.pop(key, None)

    def blocked(self, keys):
        """返回 (是否被锁, 还要等多少秒)。"""
        now = time.time()
        with self._lock:
            for k in keys:
                self._prune(k, now)
                until = self._locked.get(k)
                if until and until > now:
                    return True, int(until - now) + 1
        return False, 0

    def fail(self, keys):
        """记一次失败；到阈值就锁。返回本次是否触发锁定。"""
        now = time.time()
        locked_now = False
        with self._lock:
            for k in keys:
                self._prune(k, now)
                ts = self._fails.setdefault(k, [])
                ts.append(now)
                if len(ts) >= self.max_fails:
                    self._locked[k] = now + self.lock_s
                    self._fails.pop(k, None)
                    locked_now = True
        return locked_now

    def reset(self, keys):
        with self._lock:
            for k in keys:
                self._fails.pop(k, None)
                self._locked.pop(k, None)
