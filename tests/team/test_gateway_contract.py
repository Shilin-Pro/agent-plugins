# -*- coding: utf-8 -*-
"""统一 API 网关的契约验收（对着 README / OpenAPI 验，不照实现写）。

三条用户可见契约：
  1. 登录接口免鉴权——Web 必须先经网关登录；
  2. 其它平台接口仍然要求会话/API Key；
  3. 浏览器带凭证跨域时，ACAO 必须是具体源，不能是 `*`。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.team.helpers import http, serve

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GW_DIR = os.path.join(ROOT, "api-gateway")


class _FakeBackend(BaseHTTPRequestHandler):
    """最小平台后端：只实现网关测试需要的路径。"""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, code, obj, extra=None):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/api/health", "/health"):
            return self._json(200, {"ok": True, "backend": "fake"})
        if p == "/api/users":
            return self._json(200, {"users": [{"id": "u_boss", "name": "张总"}]})
        if p == "/api/role":
            return self._json(200, {"user": {"id": "u_boss", "role": "boss"}})
        if p == "/stock":
            return self._json(200, {"ok": True, "items": []})
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.path.split("?")[0] == "/api/login":
            return self._json(200, {"ok": True, "user": {"id": "u_boss"}},
                              extra=[("Set-Cookie",
                                      "agent_sid=fake-token; Path=/; HttpOnly")])
        return self._json(404, {"ok": False, "error": "not found"})


class GatewayContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = ThreadingHTTPServer(("127.0.0.1", 0), _FakeBackend)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()
        fake_addr = "127.0.0.1:%d" % cls.fake.server_address[1]

        cfg = {
            "api_keys": {"test_key_boss": "u_boss"},
            "backends": {"platform": fake_addr, "stock": fake_addr},
            "cors_origins": ["*"],
        }
        fd, cls.cfg_path = tempfile.mkstemp(prefix="team_gw_", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        os.environ["GW_CONFIG"] = cls.cfg_path

        if GW_DIR not in sys.path:
            sys.path.insert(0, GW_DIR)
        import gateway
        cls.gw = gateway
        # Cookie 会话校验会读平台 web_session 表：换成临时 SQLite，
        # 既验证真实查询逻辑，又不碰 data/platform/platform.db。
        cls._db_dir = tempfile.mkdtemp(prefix="team_gw_db_")
        cls._old_db_path = gateway.DB_PATH
        gateway.DB_PATH = os.path.join(cls._db_dir, "platform.db")
        gateway._store = None
        cls.store = gateway.get_store()
        cls.srv = gateway.BoundedServer(("127.0.0.1", 0), gateway.Handler)
        cls._serve = serve(cls.srv)
        cls.base = cls._serve.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._serve.__exit__(None, None, None)
        cls.fake.shutdown()
        cls.fake.server_close()
        try:
            cls.store.close()
        except Exception:  # noqa: BLE001  清理失败不影响测试结论
            pass
        cls.gw._store = None
        cls.gw.DB_PATH = cls._old_db_path
        shutil.rmtree(cls._db_dir, ignore_errors=True)
        os.environ.pop("GW_CONFIG", None)
        try:
            os.remove(cls.cfg_path)
        except OSError:
            pass

    def test_login_is_public(self):
        st, h, body = http("POST", self.base + "/api/v1/platform/api/login",
                           {"user_id": "u_boss", "password": "x"})
        self.assertEqual(st, 200, body)              # 修复前：401
        self.assertEqual(body.get("code"), 0, body)
        self.assertIn("agent_sid=fake-token", h.get("Set-Cookie") or "")

    def test_users_is_public_for_login_page(self):
        st, _, body = http("GET", self.base + "/api/v1/platform/api/users")
        self.assertEqual(st, 200, body)              # 修复前：401
        self.assertEqual(body.get("code"), 0, body)

    def test_other_platform_api_still_requires_auth(self):
        st, _, body = http("GET", self.base + "/api/v1/platform/api/role")
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), 40101)

    # ---------- 审计 P0 #1：Cookie 必须真实校验，stock 只认 API Key ----------

    def test_forged_cookie_does_not_grant_platform_access(self):
        # 修复前只判断 "agent_sid=" 子串，伪造值直接 200。
        st, _, body = http("GET", self.base + "/api/v1/platform/api/role",
                           headers={"Cookie": "agent_sid=THIS_IS_FORGED"})
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), 40101, body)

    def test_valid_cookie_session_grants_platform_access(self):
        token = self.store.create_web_session("u_boss")
        st, _, body = http("GET", self.base + "/api/v1/platform/api/role",
                           headers={"Cookie": "agent_sid=" + token})
        self.assertEqual(st, 200, body)
        self.assertEqual(body.get("code"), 0, body)

    def test_stock_rejects_forged_cookie(self):
        # stock-flow 后端自身无鉴权：网关这里必须 401，不能放行伪造 Cookie。
        st, _, body = http("GET", self.base + "/api/v1/stock/stock",
                           headers={"Cookie": "agent_sid=FORGED"})
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), 40101, body)

    def test_stock_rejects_valid_cookie_session(self):
        # 即使是真实有效的平台会话，也不能走 stock（只认 X-API-Key）。
        token = self.store.create_web_session("u_boss")
        st, _, body = http("GET", self.base + "/api/v1/stock/stock",
                           headers={"Cookie": "agent_sid=" + token})
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), 40101, body)

    def test_stock_accepts_valid_api_key(self):
        st, _, body = http("GET", self.base + "/api/v1/stock/stock",
                           headers={"X-API-Key": "test_key_boss"})
        self.assertEqual(st, 200, body)
        self.assertEqual(body.get("code"), 0, body)

    def test_stock_rejects_invalid_api_key(self):
        st, _, body = http("GET", self.base + "/api/v1/stock/stock",
                           headers={"X-API-Key": "wrong_key"})
        self.assertEqual(st, 401, body)
        self.assertEqual(body.get("code"), 40101, body)

    def test_cors_echoes_origin_for_credentialed_requests(self):
        origin = "http://127.0.0.1:5173"
        st, h, body = http("GET", self.base + "/api/v1/platform/api/users",
                           headers={"Origin": origin})
        self.assertEqual(st, 200, body)
        self.assertEqual(h.get("Access-Control-Allow-Origin"), origin)  # 修复前：*
        self.assertEqual((h.get("Access-Control-Allow-Credentials") or "").lower(), "true")
        self.assertIn("Origin", h.get("Vary") or "")

    def test_cors_header_algorithm(self):
        # 直接喂一个假 handler，验证 ACAO 计算本身；不依赖任何后端/登录。
        origin = "http://127.0.0.1:5173"

        class _Fake(object):
            headers = {"Origin": origin}

            def __init__(self):
                self.sent = {}

            def send_header(self, k, v):
                self.sent[k] = v

        fake = _Fake()
        self.gw.Handler._cors_headers(fake)
        self.assertEqual(fake.sent.get("Access-Control-Allow-Origin"), origin)
        self.assertEqual(fake.sent.get("Access-Control-Allow-Credentials"), "true")
        self.assertEqual(fake.sent.get("Vary"), "Origin")

    def test_aggregate_health(self):
        st, _, body = http("GET", self.base + "/api/v1/health")
        self.assertEqual(st, 200, body)
        self.assertEqual(body.get("code"), 0, body)
        self.assertTrue(all(v.get("up") for v in body["data"]["backends"].values()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
