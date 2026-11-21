# -*- coding: utf-8 -*-
"""平台 P0 修复回归（2026-11-21 平台/QA 审查后新增）。

锁住这些已被打穿过的边界，防止再退化：
  - S-01 知识库写能力越权（analyst/cs 不能 promote / 删别人沉淀）
  - S-02 查询缓存跨库串数据（显式选库必须命中该库）
  - QA  显式选库后指标路径不再弹跨库歧义
  - S-03 演示快捷登录的 Host / 跨站加固
  - S-05 审计可归因（user_id/dept/role 写入）
  - S-06 审计 / 知识库沉淀按归属过滤
  - S-07 账号锁定不再能被任意来源锁死
  - S-08 改密撤销全部会话
  - QA  不存在的 session_id 必须 404、超长消息必须 400

不调 LLM；DB 只读（缓存/指标路径执行的 SQL 都是 `SELECT 1 AS x` / 只读指标）。
"""
import os
import shutil
import tempfile
import time
import unittest
import uuid

from tests.team.helpers import env, http, serve

TEST_PWD = "TeamAcceptance!2026"


class PlatformP0FixTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import auth, qcache, server, store as storemod

        cls.server = server
        cls.qcache = qcache
        cls.tmp = tempfile.mkdtemp(prefix="team_p0fix_")
        cls._env = env(PLATFORM_DEFAULT_PASSWORD=TEST_PWD,
                       KB_DB_PATH=os.path.join(cls.tmp, "kb.sqlite"))
        cls._env.__enter__()
        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {"STORE": server.STORE, "CACHE": server.CACHE,
                     "GATE": server.GATE, "LOGIN": server.LOGIN}
        server.STORE = cls.store
        server.CACHE = qcache.QueryCache(cls.store)
        server.GATE = server.gatemod.Gate(cls.store)
        server.LOGIN = auth.LoginThrottle()
        cls.srv = server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
        cls._serve = serve(cls.srv)
        cls.base = cls._serve.__enter__()
        cls.users = {u["id"]: u for u in cls.store.list_users()}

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

    def _user(self, uid):
        return self.users[uid]

    def _new_session(self, uid="u_boss"):
        user = self._user(uid)
        return self.store.create_session("test", user_id=user["id"])

    def _harvest(self, question, db, sql, scope="boss"):
        return self.server.CACHE.harvest(
            question, db, sql, verified=True, creator="u_boss",
            data_version=self.qcache.data_version(
                self.server.opaths.CATALOG_DIR, db),
            scope=scope)

    # ---------- QA：会话/长度 ----------
    def test_bogus_session_returns_404(self):
        cookie = self._login()
        st, _, body = http("POST", self.base + "/api/chat",
                           {"session_id": "s_not_exist", "text": "你好"},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 404, body)
        self.assertTrue(body.get("session_not_found"))
        # 不能写出孤儿消息
        self.assertEqual(self.store.list_messages("s_not_exist"), [])

    def test_overlong_text_returns_400(self):
        cookie = self._login()
        st, _, body = http("POST", self.base + "/api/chat",
                           {"text": "x" * (self.server.MAX_TEXT_CHARS + 10)},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 400, body)
        self.assertIn("上限", body.get("error") or "")

    # ---------- S-02 / QA：显式选库 ----------
    def test_cache_respects_explicit_db(self):
        q = "P0FIX 缓存跨库隔离 " + uuid.uuid4().hex[:6]
        self._harvest(q, "excel_import", "SELECT 1 AS x")
        self._harvest(q, "demo_aftersale", "SELECT 2 AS x")
        sid = self._new_session()
        boss = self._user("u_boss")
        got = self.server._try_cache(sid, q, db_hint="excel_import",
                                     user=boss, t0=time.time())
        self.assertIsNotNone(got)
        self.assertEqual(got.get("db"), "excel_import", got)
        self.assertEqual(got.get("rows"), [{"x": 1}])

    def test_metric_explicit_db_skips_clarify(self):
        sid = self._new_session()
        boss = self._user("u_boss")
        got = self.server._try_metric(sid, "工单量", boss, time.time(),
                                      picked_db="demo_aftersale")
        self.assertIsNotNone(got)
        self.assertEqual(got.get("path"), "metric", got)
        self.assertEqual(got.get("db"), "demo_aftersale", got)

    # ---------- S-01：知识库写权限 ----------
    def test_kb_promote_requires_write_role(self):
        cookie = self._login("u_analyst")
        st, _, body = http("POST", self.base + "/api/kb/promote",
                           {"question": "P0FIX 越权沉淀", "db": "excel_import",
                            "sql": "SELECT 1 AS x"},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 403, body)
        cookie = self._login()
        st, _, body = http("POST", self.base + "/api/kb/promote",
                           {"question": "P0FIX 合法沉淀 " + uuid.uuid4().hex[:6],
                            "db": "excel_import", "sql": "SELECT 1 AS x"},
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("ok"))

    def test_kb_patterns_scope_filtered(self):
        q = "P0FIX 老板专属沉淀 " + uuid.uuid4().hex[:6]
        self._harvest(q, "excel_import", "SELECT 1 AS x", scope="boss")
        cookie = self._login("u_analyst")
        st, _, body = http("GET", self.base + "/api/kb/patterns",
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        questions = [x.get("question") for x in body.get("items") or []]
        self.assertNotIn(q, questions)
        cookie = self._login()
        st, _, body = http("GET", self.base + "/api/kb/patterns",
                           headers={"Cookie": cookie})
        self.assertIn(q, [x.get("question") for x in body.get("items") or []])

    def test_delete_pattern_cross_role_forbidden(self):
        q = "P0FIX 待删沉淀 " + uuid.uuid4().hex[:6]
        pid = self._harvest(q, "excel_import", "SELECT 1 AS x", scope="boss")
        cookie = self._login("u_ops")
        st, _, body = http("DELETE", self.base + "/api/kb/patterns/%s" % pid,
                           headers={"Cookie": cookie})
        self.assertEqual(st, 403, body)
        self.assertIsNotNone(self.store.get_pattern(pid))
        cookie = self._login()
        st, _, body = http("DELETE", self.base + "/api/kb/patterns/%s" % pid,
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        self.assertIsNone(self.store.get_pattern(pid))

    # ---------- S-05 / S-06：审计归因与归属 ----------
    def test_audit_writes_operator_columns(self):
        sid = self._new_session()
        boss = self._user("u_boss")
        self.store.add_audit(sid, "nl2s", "read", {"q": "x"}, True, "", 0,
                             user=boss)
        rows = self.store.list_audit(5)
        row = rows[0]
        self.assertEqual(row.get("user_id"), "u_boss")
        self.assertEqual(row.get("role"), "boss")
        self.assertTrue(row.get("dept"))

    def test_audit_endpoint_filters_by_owner(self):
        sid = self._new_session("u_boss")
        self.store.add_audit(sid, "nl2s", "read", {"q": "老板敏感问题"}, True,
                             "", 0, user=self._user("u_boss"))
        # ops 有 audit 页面权限，但不应看到 boss 会话的审计行
        cookie = self._login("u_ops")
        st, _, body = http("GET", self.base + "/api/audit",
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        for row in body.get("audit") or []:
            self.assertNotEqual(row.get("session_id"), sid,
                                "ops 不应看到 boss 会话的审计行")

    # ---------- S-03 / S-04：演示登录与 CSRF ----------
    def test_demo_login_rejects_cross_site_origin(self):
        st, _, body = http("POST", self.base + "/api/login/demo",
                           {"role": "boss"},
                           headers={"Origin": "http://evil.example.com"})
        self.assertEqual(st, 403, body)

    def test_demo_login_rejects_origin_null(self):
        st, _, body = http("POST", self.base + "/api/login/demo",
                           {"role": "boss"}, headers={"Origin": "null"})
        self.assertEqual(st, 403, body)

    def test_demo_login_rejects_foreign_host(self):
        st, _, body = http("POST", self.base + "/api/login/demo",
                           {"role": "boss"},
                           headers={"Host": "attacker.example:8877"})
        self.assertEqual(st, 403, body)

    # ---------- S-07：锁定隔离 ----------
    def test_login_lockout_is_per_source(self):
        from platform_app import auth
        t = auth.LoginThrottle()
        attacker = ("uip:u_boss|1.2.3.4", "ip:1.2.3.4")
        victim = ("uip:u_boss|5.6.7.8", "ip:5.6.7.8")
        for _ in range(auth.LOGIN_MAX_FAILS):
            t.fail(attacker)
        self.assertTrue(t.blocked(attacker)[0])
        self.assertFalse(t.blocked(victim)[0],
                         "攻击者不能把其他来源的合法用户锁死")

    # ---------- S-08：改密撤销会话 ----------
    def test_password_change_revokes_all_sessions(self):
        c1 = self._login()
        c2 = self._login()
        try:
            st, _, body = http("POST", self.base + "/api/password",
                               {"new_password": "NewPwd!2026",
                                "confirm": "NewPwd!2026"},
                               headers={"Cookie": c1})
            self.assertEqual(st, 200, body)
            self.assertGreaterEqual(body.get("revoked_sessions") or 0, 1)
            st, _, _ = http("GET", self.base + "/api/sessions",
                            headers={"Cookie": c2})
            self.assertEqual(st, 401, "旧会话必须失效")
            st, _, _ = http("GET", self.base + "/api/sessions",
                            headers={"Cookie": c1})
            self.assertEqual(st, 401, "改密会话自身也必须失效")
        finally:
            self.store.set_password("u_boss", TEST_PWD)


    # ---------- 知识审批/知识库：GET 路由回归 ----------
    # 教训：这两个接口曾误挂进 do_POST，看板 GET 请求 404 被前端 catch 吃掉，
    # 面板"凭空消失"（数据在库里、接口 404，最难排查的那种）。
    def test_learning_pending_get_is_routed(self):
        cookie = self._login()
        st, _, body = http("GET", self.base + "/api/learning/pending",
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        self.assertIn("items", body)

    def test_knowledge_stats_get_is_routed(self):
        cookie = self._login()
        st, _, body = http("GET", self.base + "/api/knowledge/stats",
                           headers={"Cookie": cookie})
        self.assertEqual(st, 200, body)
        self.assertIn("items", body)

    def test_learning_pending_rejects_cs(self):
        cookie = self._login("u_cs")
        st, _, body = http("GET", self.base + "/api/learning/pending",
                           headers={"Cookie": cookie})
        self.assertEqual(st, 403, body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
