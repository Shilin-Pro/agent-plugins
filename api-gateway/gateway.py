# -*- coding: utf-8 -*-
"""统一 API 网关（独立进程，默认 :8900）。

定位：在现有两个 HTTP 服务前面加一层"统一入口"，后端代码零改动。
  - platform_app :  http://127.0.0.1:8800   （对话/会话/写操作/审计/知识库/统计）
  - stock-flow   :  http://127.0.0.1:8801   （商品流转事件/监控）

对外只暴露一套规范接口，Web 和桌面软件都连这一个端口：
  - 统一前缀   /api/v1/...
  - 统一信封   {"code":0,"message":"ok","data":{...},"trace_id":"..."}
  - 统一鉴权   Web 走 Cookie 会话；桌面/脚本走 API Key（X-API-Key）
  - 统一错误码 0 成功，4xxxx 客户端，5xxxx 服务端（见 ERR 表）
  - CORS       OPTIONS 预检 + 可配置白名单
  - 链路追踪   每请求一个 trace_id，回显在响应头和信封里

鉴权怎么做到"后端零改动"
------------------------
后端只认 agent_sid Cookie（见 platform_app/auth.py）。网关对 API Key 请求：
  1. 校验 X-API-Key -> 拿到配置里的 user_id
  2. 用 store.Store.create_web_session(uid) 建一个服务端会话
  3. 把 agent_sid=<token> 注入Cookie后转发
后端看到的就是一个普通登录会话，RBAC 照常生效。客户端永远不知道内部 Cookie。

Cookie 请求**必须真实校验会话**（审计 P0 #1）：
  从 Cookie 头精确取出 agent_sid 的值，调 store.get_web_session(token)
  查 web_session 表；不存在/过期一律 401。
  以前这里只判断 Cookie 里有没有 "agent_sid=" 子串，伪造任意值即被当成已登录；
  而 stock-flow 后端自身没有鉴权，等于网关替它开了一道后门。

stock 后端只接受 X-API-Key
-------------------------
stock-flow 的事件入库/重放会直接改库存，后端自身不认 Cookie。
所以 /api/v1/stock/* 走 auth_mode="apikey"：Cookie 会话不适用，只认 X-API-Key。

安全边界（务必读 README）
------------------------
- API Key 是明文配置，演示级。生产必须放环境变量/密钥管理，并走 HTTPS。
- 网关不自己的做写操作，所有权限判断仍由后端 RBAC 完成，网关不放行越权请求。
- 只绑定 127.0.0.1；要外网访问请前面挂 Nginx + TLS，不要直接暴露。
"""
import json
import os
import sys
import time
import uuid
import threading
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urlencode

# 让网关能 import platform_app.store（复用建会话能力，不改后端一行代码）
AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if AGENT_ROOT not in sys.path:
    sys.path.insert(0, AGENT_ROOT)

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("GW_CONFIG", os.path.join(HERE, "config.json"))
OPENAPI_PATH = os.path.join(HERE, "openapi.json")
DB_PATH = os.path.join(AGENT_ROOT, "data", "platform", "platform.db")

# ---------------- 统一错误码 ----------------
ERR = {
    0: "ok",
    40001: "bad_request",
    40002: "invalid_json",
    40101: "unauthorized",
    40301: "forbidden",
    40401: "not_found",
    40501: "method_not_allowed",
    40901: "conflict",
    41301: "payload_too_large",
    42901: "rate_limited",
    50001: "internal_error",
    50201: "upstream_unavailable",
    50401: "upstream_timeout",
}

# 后端 HTTP 状态码 -> 网关统一错误码
HTTP_TO_CODE = {
    400: 40001, 401: 40101, 403: 40301, 404: 40401,
    405: 40501, 409: 40901, 413: 41301, 429: 42901,
    500: 50001, 502: 50201, 503: 50201, 504: 50401,
}

MAX_WORKERS = int(os.environ.get("GW_MAX_WORKERS", "32"))
UPSTREAM_TIMEOUT = float(os.environ.get("GW_TIMEOUT", "60"))
MAX_BODY = 8 * 1024 * 1024
_SEMAPHORE = threading.BoundedSemaphore(MAX_WORKERS)


def load_config():
    with open(CONFIG_PATH, encoding="utf-8-sig") as f:
        return json.load(f)


CFG = load_config()
# 平台后端的公开端点：登录页必须先拿到用户列表/登录，不能要求先有会话。
# 路径是「转发到后端之后」的形式（不含 /api/v1/platform 前缀）。
PUBLIC_PATHS = {"/api/login", "/api/users", "/api/logout", "/api/health"}
API_KEYS = CFG.get("api_keys", {})           # {"key": "user_id"}
BACKENDS = CFG.get("backends", {})           # {"platform": "127.0.0.1:8800", ...}
CORS_ORIGINS = CFG.get("cors_origins", ["*"])

# 平台会话 Cookie 名（与 platform_app/auth.py 的 COOKIE_NAME 保持一致）
COOKIE_NAME = "agent_sid"


def cookie_token(cookie_header):
    """从 Cookie 头里精确取出 agent_sid 的值；没有返回 None。

    注意：不能用子串判断（`"agent_sid=" in cookie`）——那样任造一个
    `agent_sid=FORGED` 就会被当成已登录（审计 P0 #1）。
    """
    for part in (cookie_header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name.strip() == COOKIE_NAME:
            return value.strip().strip('"')
    return None

# 网关自己的 Store 实例：仅用于给 API Key 建会话，与后端共享同一个 SQLite 文件。
_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                from platform_app.store import Store
                _store = Store(DB_PATH)
    return _store


def new_envelope(code=0, data=None, trace_id=None, message=None):
    return {
        "code": code,
        "message": message or ERR.get(code, "error"),
        "data": data,
        "trace_id": trace_id or uuid.uuid4().hex[:16],
        "ts": int(time.time() * 1000),
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "UniGate/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[gw] " + (fmt % args) + "\n")

    # ---------- 基础响应 ----------
    def _send(self, http_code, obj, extra_headers=None, trace_id=None):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(http_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Trace-Id", trace_id or (obj.get("trace_id") or ""))
        self._cors_headers()
        for k, v in (extra_headers or []):
            self.send_header(k, str(v))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _cors_headers(self):
        origin = self.headers.get("Origin") or ""
        allow = ""
        if origin:
            # 浏览器规定：请求带 credentials 时，ACAO 不能是 `*`，必须回具体源。
            # 所以即使配置是通配符，也对当前 Origin 回显；不在白名单就不回 ACAO。
            if "*" in CORS_ORIGINS or origin in CORS_ORIGINS:
                allow = origin
            self.send_header("Vary", "Origin")
        elif CORS_ORIGINS and "*" not in CORS_ORIGINS:
            allow = CORS_ORIGINS[0]
        if allow:
            self.send_header("Access-Control-Allow-Origin", allow)
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type,Authorization,X-API-Key,X-Trace-Id")

    def _read_body(self):
        raw = self.headers.get("Content-Length") or "0"
        try:
            n = int(raw)
        except (TypeError, ValueError):
            raise ValueError("bad content-length")
        if n < 0 or n > MAX_BODY:
            raise OverflowError(n)
        return self.rfile.read(n) if n else b""

    # ---------- 鉴权 ----------
    def _resolve_auth(self, allow_cookie=True):
        """返回 (status, user_id, inject_cookie)。

        status: ok / anonymous / bad_key / bad_cookie / cookie_not_allowed / error。

        Cookie 会话必须**真实校验**（审计 P0 #1）：从 Cookie 头精确解析
        agent_sid 的 token，再查平台 web_session 表；不存在/过期一律 bad_cookie。
        以前只判断 `"agent_sid=" in cookie` 子串，任何人伪造
        `Cookie: agent_sid=FORGED` 都会被当成已登录。
        """
        key = self.headers.get("X-API-Key") or ""
        if key:
            uid = API_KEYS.get(key)
            if not uid:
                return "bad_key", None, None
            try:
                token = get_store().create_web_session(uid)
                return "ok", uid, "agent_sid=" + token
            except Exception as e:
                sys.stderr.write("[gw] create session failed: %s\n" % e)
                return "error", None, None

        token = cookie_token(self.headers.get("Cookie"))
        if not token:
            return "anonymous", None, None
        if not allow_cookie:
            # stock-flow 后端自身没有鉴权，只能由网关用 API Key 放行；
            # Cookie 会话不适用于 /api/v1/stock/*。
            return "cookie_not_allowed", None, None
        try:
            user = get_store().get_web_session(token)
        except Exception as e:
            sys.stderr.write("[gw] verify session failed: %s\n" % e)
            return "error", None, None
        if not user:
            return "bad_cookie", None, None
        return "ok", user.get("id"), None

    # ---------- 转发 ----------
    def _proxy(self, backend, upstream_path, trace_id, inject_cookie=None,
               require_auth=True, allow_cookie=True):
        """把请求转发到后端，并把后端响应包成统一信封。"""
        addr = BACKENDS.get(backend)
        if not addr:
            return self._send(502, new_envelope(50201, trace_id=trace_id,
                                                message="backend %s not configured" % backend))
        host, _, port_s = addr.partition(":")
        port = int(port_s or "80")

        # 先消费请求体：鉴权失败也要读掉，否则同一条 keep-alive 连接上的
        # 下一个请求会把残留 body 当请求行解析，出现莫名的 400。
        try:
            body = self._read_body()
        except OverflowError:
            return self._send(413, new_envelope(41301, trace_id=trace_id))
        except ValueError:
            return self._send(400, new_envelope(40001, trace_id=trace_id))

        auth_status, uid, cookie = self._resolve_auth(allow_cookie=allow_cookie)
        if auth_status == "bad_key":
            return self._send(401, new_envelope(40101, trace_id=trace_id,
                                                message="invalid api key"))
        if auth_status == "bad_cookie":
            return self._send(401, new_envelope(40101, trace_id=trace_id,
                                                message="invalid or expired session cookie"))
        if auth_status == "cookie_not_allowed":
            return self._send(401, new_envelope(
                40101, trace_id=trace_id,
                message="stock api requires X-API-Key (cookie session not accepted)"))
        if auth_status == "error":
            return self._send(500, new_envelope(50001, trace_id=trace_id,
                                                message="session create failed"))
        if require_auth and auth_status == "anonymous":
            return self._send(401, new_envelope(40101, trace_id=trace_id,
                                                message="login required or provide X-API-Key"))

        # 逐跳头不透传；身份相关头由网关注入
        hop = {"host", "connection", "content-length", "transfer-encoding",
               "upgrade", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "keep-alive"}
        headers = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in hop or lk == "x-api-key":
                continue
            headers[k] = v
        final_cookie = cookie or inject_cookie
        if final_cookie:
            # 合并而不是覆盖：保留客户端其它 Cookie，注入服务端会话
            old = headers.get("Cookie")
            headers["Cookie"] = (old + "; " + final_cookie) if old else final_cookie
        headers["X-Trace-Id"] = trace_id
        headers["Host"] = addr

        try:
            conn = http.client.HTTPConnection(host, port, timeout=UPSTREAM_TIMEOUT)
            conn.request(self.command, upstream_path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            ctype = resp.getheader("Content-Type", "")
            conn.close()
        except http.client.SocketTimeout:
            return self._send(504, new_envelope(50401, trace_id=trace_id))
        except (ConnectionRefusedError, OSError) as e:
            return self._send(502, new_envelope(50201, trace_id=trace_id,
                                                message="upstream down: %s" % e))

        # 解包后端 JSON
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            payload = {"raw": raw.decode("utf-8", "replace")[:2000]}

        # 后端 Set-Cookie 要透传给 Web 客户端（登录接口）
        set_cookie = resp.getheader("Set-Cookie")
        extra = [("Set-Cookie", set_cookie)] if set_cookie else None

        # 业务成功只信 HTTP 状态码。注意不能用 payload["ok"] 判断：
        # 平台 /api/stats/summary 把「成功数」也命名成 ok（如 ok:99），
        # 拿它当布尔标志会把正常的统计响错误判成失败。
        # 后端所有真实错误都用非 2xx 表达（401/403/404/409/500...）。
        if 200 <= status < 300:
            code = 0
        else:
            code = HTTP_TO_CODE.get(status, 50001)
        env = new_envelope(code, payload, trace_id)
        # HTTP 状态码跟随后端，但统一信封里 code 才是权威
        http_out = status if 200 <= status < 600 else 502
        return self._send(http_out, env, extra, trace_id)

    # ---------- 路由 ----------
    def _route(self, trace_id):
        u = urlparse(self.path)
        path = u.path
        query = u.query
        suffix = ("?" + query) if query else ""

        # 公开端点：聚合健康
        if path == "/api/v1/health" and self.command == "GET":
            return self._health(trace_id)
        # 接口契约
        if path in ("/api/v1/openapi.json", "/openapi.json") and self.command == "GET":
            return self._openapi(trace_id)
        # 根路径：给个说明
        if path in ("/", "/api", "/api/v1") and self.command == "GET":
            return self._send(200, new_envelope(0, {
                "service": "unified-api-gateway", "version": "1.0",
                "docs": "/api/v1/openapi.json", "health": "/api/v1/health",
                "platform_prefix": "/api/v1/platform", "stock_prefix": "/api/v1/stock",
            }, trace_id))

        # 平台服务：/api/v1/platform/api/xxx -> 后端 /api/xxx
        # 兼容两种写法：带 api 段（/api/v1/platform/api/role）和不带（/api/v1/platform/role）
        if path.startswith("/api/v1/platform/"):
            rest = path[len("/api/v1/platform/"):]
            upstream = (rest if rest.startswith("api/") else "/api/" + rest) + suffix
            if not upstream.startswith("/"):
                upstream = "/" + upstream
            public = upstream.split("?", 1)[0] in PUBLIC_PATHS
            return self._proxy("platform", upstream, trace_id,
                               require_auth=not public)

        # 商品流转：/api/v1/stock/xxx -> 后端 /xxx（该后端无鉴权，网关强制 API Key）
        # allow_cookie=False：Cookie 会话一律 401，只认 X-API-Key（审计 P0 #1）。
        if path.startswith("/api/v1/stock/"):
            upstream = "/" + path[len("/api/v1/stock/"):] + suffix
            return self._proxy("stock", upstream, trace_id, require_auth=True,
                               allow_cookie=False)

        return self._send(404, new_envelope(40401, trace_id=trace_id,
                                            message="no such endpoint: " + path))

    def _health(self, trace_id):
        results = {}
        for name, addr in BACKENDS.items():
            host, _, port_s = addr.partition(":")
            try:
                conn = http.client.HTTPConnection(host, int(port_s or 80), timeout=2)
                conn.request("GET", "/api/health" if name == "platform" else "/health")
                r = conn.getresponse()
                r.read()
                results[name] = {"up": r.status < 500, "http": r.status}
                conn.close()
            except Exception as e:
                results[name] = {"up": False, "error": str(e)[:80]}
        all_up = all(v.get("up") for v in results.values())
        return self._send(200 if all_up else 503,
                          new_envelope(0 if all_up else 50201,
                                       {"gateway": "up", "backends": results}, trace_id))

    def _openapi(self, trace_id):
        try:
            with open(OPENAPI_PATH, encoding="utf-8") as f:
                doc = json.load(f)
            return self._send(200, new_envelope(0, doc, trace_id))
        except Exception as e:
            return self._send(500, new_envelope(50001, trace_id=trace_id,
                                                message=str(e)[:120]))

    # ---------- HTTP 方法 ----------
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_PUT(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()

    def _dispatch(self):
        trace_id = self.headers.get("X-Trace-Id") or uuid.uuid4().hex[:16]
        if not _SEMAPHORE.acquire(blocking=False):
            return self._send(429, new_envelope(42901, trace_id=trace_id,
                                                message="gateway busy, retry later"))
        try:
            self._route(trace_id)
        except Exception as e:
            sys.stderr.write("[gw] 500 trace=%s %s\n" % (trace_id, e))
            self._send(500, new_envelope(50001, trace_id=trace_id,
                                         message="gateway internal error"))
        finally:
            _SEMAPHORE.release()


class BoundedServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    port = int(os.environ.get("GW_PORT", "8900"))
    srv = BoundedServer(("127.0.0.1", port), Handler)
    print("=" * 60)
    print("统一 API 网关   http://127.0.0.1:%d" % port)
    print("  健康检查     GET  /api/v1/health")
    print("  接口契约     GET  /api/v1/openapi.json")
    print("  平台服务     /api/v1/platform/*  -> %s" % BACKENDS.get("platform"))
    print("  商品流转     /api/v1/stock/*     -> %s" % BACKENDS.get("stock"))
    print("  Web 鉴权     Cookie agent_sid（校验平台会话）")
    print("  桌面鉴权     X-API-Key（%d 个已配置）" % len(API_KEYS))
    print("  并发上限     %d" % MAX_WORKERS)
    print("=" * 60)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
        srv.server_close()


if __name__ == "__main__":
    main()
