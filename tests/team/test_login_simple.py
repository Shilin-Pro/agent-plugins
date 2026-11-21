# -*- coding: utf-8 -*-
"""登录简化回归：本机快捷登录 + 登录后自助设口令。

用户诉求：账号口令设置要简单——不用去 .env 翻口令、不用跑 CLI 重置，
点角色就能进；想设自己的口令，登录后点一下即可。
"""
import json
import os
import shutil
import tempfile
import unittest

from tests.team.helpers import env, http, serve

TEST_PWD = "TeamAcceptance!2026"


class DemoLoginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import auth, qcache, server, store as storemod
        cls.server = server
        cls.tmp = tempfile.mkdtemp(prefix="team_login_")
        cls._env = env(PLATFORM_DEFAULT_PASSWORD=TEST_PWD)
        cls._env.__enter__()
        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {"STORE": server.STORE, "CACHE": server.CACHE,
                     "GATE": server.GATE, "LOGIN": server.LOGIN}
        server.STORE = cls.store
        server.CACHE = qcache.QueryCache(cls.store)
        server.GATE = server.gatemod.Gate()
        server.LOGIN = auth.LoginThrottle()
        cls.srv = server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
        cls._serve = serve(cls.srv)
        cls.base = cls._serve.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._serve.__exit__(None, None, None)
        for k, v in cls._orig.items():
            setattr(cls.server, k, v)
        cls.store.close()
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _cookie(self, resp_headers):
        return (resp_headers.get("Set-Cookie") or "").split(";")[0]

    def test_demo_login_any_role(self):
        for role, uid in (("boss", "u_boss"), ("cs", "u_cs")):
            st, h, body = http("POST", self.base + "/api/login/demo", {"role": role})
            self.assertEqual(st, 200, body)
            self.assertTrue(body.get("ok"), body)
            self.assertEqual(body["user"]["id"], uid)
            self.assertIn("agent_sid=", self._cookie(h))

    def test_demo_login_unknown_role(self):
        st, _, body = http("POST", self.base + "/api/login/demo", {"role": "root"})
        self.assertEqual(st, 400, body)

    def test_demo_login_can_be_disabled(self):
        with env(PLATFORM_DEMO_LOGIN="0"):
            st, _, body = http("POST", self.base + "/api/login/demo", {"role": "boss"})
            self.assertEqual(st, 403, body)
            self.assertTrue(body.get("demo_disabled"))

    def test_set_password_after_demo_login(self):
        st, h, body = http("POST", self.base + "/api/login/demo", {"role": "ops"})
        self.assertEqual(st, 200, body)
        cookie = self._cookie(h)
        st, _, body = http("POST", self.base + "/api/password",
                           {"new_password": "my-own-pass", "confirm": "my-own-pass"},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("ok"), body)
        # 新口令可以登录
        st, _, body = http("POST", self.base + "/api/login",
                           {"user_id": "u_ops", "password": "my-own-pass"})
        self.assertEqual(st, 200, body)
        # 旧口令不再可用
        st, _, body = http("POST", self.base + "/api/login",
                           {"user_id": "u_ops", "password": TEST_PWD})
        self.assertEqual(st, 401, body)

    def test_password_too_short_rejected(self):
        st, h, _ = http("POST", self.base + "/api/login/demo", {"role": "analyst"})
        cookie = self._cookie(h)
        st, _, body = http("POST", self.base + "/api/password",
                           {"new_password": "123", "confirm": "123"},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 400, body)

    def test_password_mismatch_rejected(self):
        st, h, _ = http("POST", self.base + "/api/login/demo", {"role": "analyst"})
        cookie = self._cookie(h)
        st, _, body = http("POST", self.base + "/api/password",
                           {"new_password": "abcdef12", "confirm": "abcdef34"},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 400, body)
        self.assertIn("不一致", body.get("error") or "")

    def test_password_requires_login(self):
        st, _, body = http("POST", self.base + "/api/password",
                           {"new_password": "abcdef12"})
        self.assertEqual(st, 401, body)

    def test_quick_link_logs_in_and_redirects(self):
        # 书签式快捷登录：/quick?role=boss -> 302 + Set-Cookie + / 可直接用
        import urllib.request
        import http.cookiejar as cookiejar
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cookiejar.CookieJar()))
        req = urllib.request.Request(self.base + "/quick?role=boss")
        with opener.open(req, timeout=10) as r:
            self.assertEqual(r.status, 200)      # 跟随 302 后拿到首页
        with opener.open(urllib.request.Request(self.base + "/api/role"), timeout=10) as r:
            body = __import__("json").loads(r.read().decode())
        self.assertEqual(body["user"]["id"], "u_boss")

    def test_quick_link_disabled_redirects_to_login(self):
        import urllib.request
        import urllib.error
        import http.cookiejar as cookiejar
        with env(PLATFORM_DEMO_LOGIN="0"):
            req = urllib.request.Request(self.base + "/quick?role=boss")
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    html = r.read().decode()
                self.assertIn("loginMask", html)
            except urllib.error.HTTPError as e:
                self.assertEqual(e.code, 200)

    def test_index_html_has_new_ui(self):
        st, _, html = http("GET", self.base + "/")
        self.assertEqual(st, 200)
        for marker in ("快捷进入", "口令登录", "设置登录口令", "新建对话", "renderChips"):
            self.assertIn(marker, html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
