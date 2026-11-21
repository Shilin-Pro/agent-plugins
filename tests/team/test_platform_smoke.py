# -*- coding: utf-8 -*-
"""平台冒烟 + 知识库问答（用户故事级）。

故事：
  1. 运维启动平台，健康检查可用、插件清单包含 kb；
  2. 老板登录后问「员工出差住宿标准是多少？」，应返回知识库原文（不 500）；
  3. 登录用户绝不能从 /api/users 拿到部门/角色/口令哈希；
  4. 改 .env 口令后没重置时，系统要能发现「配置与库不一致」。
"""
import os
import shutil
import sqlite3
import tempfile
import unittest

from tests.team.helpers import env, http, read_audit, read_usage, seed_kb, serve

TEST_PWD = "TeamAcceptance!2026"


class PlatformSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import auth, qcache, server, store as storemod

        cls.server = server
        cls.tmp = tempfile.mkdtemp(prefix="team_platform_")
        cls._env = env(PLATFORM_DEFAULT_PASSWORD=TEST_PWD,
                       KB_DB_PATH=os.path.join(cls.tmp, "kb.sqlite"))
        cls._env.__enter__()                     # 本类生命周期内保持测试配置

        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {
            "STORE": server.STORE,
            "CACHE": server.CACHE,
            "GATE": server.GATE,
            "LOGIN": server.LOGIN,
        }
        server.STORE = cls.store
        server.CACHE = qcache.QueryCache(cls.store)
        server.GATE = server.gatemod.Gate()
        server.LOGIN = auth.LoginThrottle()

        seed_kb(os.environ["KB_DB_PATH"], title="员工差旅报销制度")

        cls.srv = server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
        cls._serve = serve(cls.srv)
        cls.base = cls._serve.__enter__()
        cls.cookie = ""

    @classmethod
    def tearDownClass(cls):
        cls._serve.__exit__(None, None, None)
        for k, v in cls._orig.items():
            setattr(cls.server, k, v)
        cls.store.close()
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---------- 工具 ----------
    def _login(self, uid="u_boss", password=TEST_PWD):
        st, h, body = http("POST", self.base + "/api/login",
                           {"user_id": uid, "password": password})
        self.assertEqual(st, 200, body)
        cookie = (h.get("Set-Cookie") or "").split(";")[0]
        self.assertIn("agent_sid=", cookie)
        return cookie

    def _chat(self, text, cookie):
        st, _, body = http("POST", self.base + "/api/chat",
                           {"session_id": self.sid, "text": text},
                           headers={"Cookie": cookie}, timeout=90)
        return st, body

    # ---------- 用例 ----------
    def test_health_and_plugins(self):
        st, _, body = http("GET", self.base + "/api/health")
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("ok"))
        self.assertIn("kb", body.get("plugins") or [])
        self.assertEqual(body.get("problems"), [])

    def test_users_have_no_sensitive_fields(self):
        st, _, body = http("GET", self.base + "/api/users")
        self.assertEqual(st, 200, body)
        users = body.get("users") or []
        self.assertTrue(users)
        for u in users:
            self.assertEqual(set(u.keys()), {"id", "name"}, u)

    def test_boss_login_then_kb_question(self):
        cookie = self._login("u_boss")
        st, _, body = http("POST", self.base + "/api/sessions", {},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        self.sid = body["session_id"]

        st, body = self._chat("员工出差住宿标准是多少？", cookie)
        self.assertEqual(st, 200, body)          # 修复前：500
        self.assertTrue(body.get("ok"), body)
        self.assertTrue(body.get("kb_direct"), body)
        self.assertIn("500", body.get("answer") or "")
        self.assertTrue((body.get("refs") or [])[0].startswith("kb:"))

        usages = read_usage(os.path.join(self.tmp, "platform.db"))
        kb_rows = [u for u in usages if u["plugin"] == "kb"]
        self.assertTrue(kb_rows, usages)
        self.assertEqual(kb_rows[0]["user_id"], "u_boss")
        self.assertEqual(kb_rows[0]["role"], "boss")
        self.assertEqual(kb_rows[0]["intent"], "kb:direct")

        audits = read_audit(os.path.join(self.tmp, "platform.db"))
        self.assertTrue(any(a["action"] == "kb_direct" and a["ok"] == 1
                            for a in audits), audits)

    def test_cs_login_still_works(self):
        # 权限收口不能把普通角色的登录/查数入口一起关掉
        cookie = self._login("u_cs")
        st, _, body = http("POST", self.base + "/api/sessions", {},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)

    def test_cache_miss_reaches_llm(self):
        # 缓存未命中 + 知识库未命中时必须继续走主 LLM，不能返回 None
        from unittest import mock
        sid = self.store.create_session("cache-miss", user_id="u_boss")
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        canned = {"decision": {}, "answer": "stub-answer", "llm_hops": 1}
        with mock.patch.object(self.server.orch, "handle", return_value=canned):
            out = self.server.handle_chat(sid, "你好，介绍一下你自己", user=user)
        self.assertIsNotNone(out)
        self.assertEqual((out or {}).get("answer"), "stub-answer")

    def test_default_db_filled_when_llm_omits_it(self):
        # LLM 决策常把 db 留空；平台应补 DEFAULT_DB，而不是让插件 BAD_PARAMS。
        import json
        from unittest import mock
        sid = self.store.create_session("db-default", user_id="u_boss")
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        canned = {"decision": {"plugin": "nl2s", "params": {
            "db": "", "question": "2026年1月下的订单有多少"}},
            "answer": "stub", "llm_hops": 1}
        with mock.patch.object(self.server.orch, "handle", return_value=canned):
            out = self.server.handle_chat(sid, "2026年1月下的订单有多少", user=user)
        self.assertTrue((out or {}).get("ok"), out)
        audits = [a for a in self.store.list_audit(10) if a["plugin"] == "nl2s"]
        self.assertTrue(audits, "缺少 nl2s 审计")
        params = json.loads(audits[0]["params"])
        self.assertEqual(params.get("db"), "excel_import")

    def test_history_does_not_disable_tool_routing(self):
        # 非追问的新问题不应把历史塞给决策层（否则规则路由被禁用、LLM 易直接作答）
        from unittest import mock
        sid = self.store.create_session("history-route", user_id="u_boss")
        self.store.add_message(sid, "user", "本月销售额")
        self.store.add_message(sid, "assistant", "0")
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        seen = {}
        canned = {"decision": {"plugin": "nl2s", "params": {"db": "excel_import"}},
                  "answer": "stub", "llm_hops": 1}

        def fake_handle(*a, **kw):
            seen.update(kw)
            return canned

        with mock.patch.object(self.server.orch, "handle", fake_handle):
            self.server.handle_chat(sid, "2026年1月下的订单有多少", user=user)
        self.assertEqual(seen.get("history"), [],
                         "非追问不应带 history 给决策层")

        with mock.patch.object(self.server.orch, "handle", fake_handle):
            self.server.handle_chat(sid, "那广州呢", user=user)
        hist = seen.get("history") or []
        self.assertTrue(hist, "追问应带历史")
        self.assertNotIn("那广州呢", [m.get("content") for m in hist],
                         "history 不应包含当前这句")

    def test_unknown_db_falls_back_to_default(self):
        # LLM 可能把「订单」臆造成 order_db；未知库必须回退默认库。
        import json
        from unittest import mock
        sid = self.store.create_session("db-unknown", user_id="u_boss")
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        canned = {"decision": {"plugin": "nl2s", "params": {
            "db": "order_db", "question": "2026年3月下的订单有多少"}},
            "answer": "stub", "llm_hops": 1}
        with mock.patch.object(self.server.orch, "handle", return_value=canned):
            out = self.server.handle_chat(sid, "2026年3月下的订单有多少", user=user)
        self.assertTrue((out or {}).get("ok"), out)
        audits = [a for a in self.store.list_audit(10) if a["plugin"] == "nl2s"]
        self.assertTrue(audits)
        self.assertEqual(json.loads(audits[0]["params"]).get("db"), "excel_import")

    def test_session_export_endpoint(self):
        cookie = self._login("u_boss")
        st, _, body = http("POST", self.base + "/api/sessions", {},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        sid = body["session_id"]
        self.sid = sid
        st, body = self._chat("员工出差住宿标准是多少？", cookie)
        self.assertEqual(st, 200, body)
        st, _, md = http("GET", self.base + "/api/sessions/%s/export?format=md" % sid,
                         headers={"Cookie": cookie})
        self.assertEqual(st, 200, md)
        self.assertIn("运行轨迹", md)
        st, _, js = http("GET", self.base + "/api/sessions/%s/export?format=jsonl" % sid,
                         headers={"Cookie": cookie})
        self.assertEqual(st, 200, js)
        import json
        if isinstance(js, dict):
            rows = [js]
        else:
            rows = [json.loads(x) for x in js.strip().splitlines()]
        self.assertTrue(rows and rows[0].get("turn_id"))
        st, _, tr = http("GET", self.base + "/api/sessions/%s/traces" % sid,
                         headers={"Cookie": cookie})
        self.assertEqual(st, 200, tr)
        self.assertTrue(tr.get("traces"))

    def test_configured_password_drift_is_detectable(self):
        self.assertTrue(self.store.configured_password_matches("u_boss"))
        with env(PLATFORM_DEFAULT_PASSWORD="Drifted!Passw0rd"):
            self.assertFalse(self.store.configured_password_matches("u_boss"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
