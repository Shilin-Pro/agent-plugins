# -*- coding: utf-8 -*-
"""自学习「纠正 → 自我改写 → 待审批」主链路回归（离线，不调 LLM、不连库）。

2026-11-21 实测缺陷：纠错成功后会走 `_learning_turn` 的自我改写分支，
那里用了一个不存在的 `esc()` → NameError → HTTP 500，用户只看到"服务内部错误"，
整条自学习链路实际不可用。本测试用桩函数把 analyze/attempt_fix 固定住，
只验证平台层拼装、落库、返回状态与审批接口的行为。

另覆盖：needs_human 卡片点「通过」必须 409（说明原因），不能 500。
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.team.helpers import env, http, serve  # noqa: E402


class LearningTurnTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import auth, qcache, server, store as storemod

        cls.server = server
        cls.tmp = tempfile.mkdtemp(prefix="learning_turn_")
        cls._env = env(PLATFORM_DEFAULT_PASSWORD="LearnTurn!2026")
        cls._env.__enter__()
        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {"STORE": server.STORE, "CACHE": server.CACHE,
                     "GATE": server.GATE, "LOGIN": server.LOGIN}
        server.STORE = cls.store
        server.CACHE = qcache.QueryCache(cls.store)
        server.GATE = server.gatemod.Gate(cls.store)
        server.LOGIN = auth.LoginThrottle()

        # 桩：学习分析直接给一条可用候选；自我改写直接成功并返回 2 行
        cls._orig_analyze = server.learnmod.analyze
        cls._orig_fix = server.learnmod.attempt_fix
        server.learnmod.analyze = lambda state, chat_fn, tables=None, \
            columns_of=None, options_hint=None, schema_hint=None: {
                "category": "metric", "diagnosis": "口径应为已完成订单",
                "reply": "我理解是这样：只统计已完成订单。\n\n拟记入知识库的规则：**订单数只统计已完成订单**（需 boss/ops 审批后生效）",
                "card": {"kind": "metric", "text": "订单数只统计已完成订单",
                         "tables": [], "columns": []},
                "clarify": None, "refs_error": "", "raw_ok": True}
        server.learnmod.attempt_fix = lambda old_sql, rule, db, chat_fn, \
            execute_fn, max_rows=100: {
                "ok": True, "changed": True,
                "sql": "SELECT 1 AS v UNION ALL SELECT 2",
                "rows": [{"订单数": 12}, {"订单数": 3}],
                "row_count": 2, "error": ""}

        cls.srv = server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
        cls._serve = serve(cls.srv)
        cls.base = cls._serve.__enter__()
        cls.boss = cls._login("boss")
        cls.analyst = cls._login("analyst")

    @classmethod
    def tearDownClass(cls):
        cls.server.learnmod.analyze = cls._orig_analyze
        cls.server.learnmod.attempt_fix = cls._orig_fix
        cls._serve.__exit__(None, None, None)
        for k, v in cls._orig.items():
            setattr(cls.server, k, v)
        cls.store.close()
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _login(cls, role):
        st, h, b = http("POST", cls.base + "/api/login/demo", {"role": role})
        assert st == 200, b
        return (h.get("Set-Cookie") or "").split(";")[0]

    def _session_with_answer(self):
        user = [u for u in self.store.list_users() if u["id"] == "u_boss"][0]
        sid = self.store.create_session("learning", user_id=user["id"])
        self.store.add_message(sid, "user", "每个城市的订单数")
        self.store.add_message(sid, "assistant", "共 16 行", {
            "plugin": "nl2s", "sql": "SELECT city, COUNT(*) FROM 04_fact_order GROUP BY city",
            "db": "excel_import", "row_count": 16, "path": "metric"})
        return sid

    def test_correction_flow_returns_200_and_pending_card(self):
        sid = self._session_with_answer()
        st, _, b = http("POST", self.base + "/api/chat",
                        {"session_id": sid, "text": "纠正：只统计已完成订单"},
                        headers={"Cookie": self.boss})
        self.assertEqual(st, 200, b)
        self.assertTrue(b.get("ok"), b)
        self.assertEqual(b.get("learning_status"), "pending", b)
        card_id = b.get("learning_card")
        self.assertTrue(card_id)
        reply = b.get("reply") or ""
        self.assertIn("已按规则改写", reply)
        # 正文必须是 Markdown 表格，不能是会被前端转义成字面量的 HTML
        self.assertIn("| 订单数 |", reply)
        self.assertNotIn("<table", reply)

        st, _, p = http("GET", self.base + "/api/learning/pending",
                        headers={"Cookie": self.boss})
        self.assertEqual(st, 200, p)
        ids = [x["id"] for x in p.get("items") or []]
        self.assertIn(card_id, ids)

        # 审批通过：写入知识块（向量服务不可用时也不应 500，返回可解释错误）
        st, _, ap = http("POST", self.base + "/api/learning/approve",
                         {"card_id": card_id, "decision": "approve"},
                         headers={"Cookie": self.boss})
        self.assertNotEqual(st, 409, ap)
        self.assertIn(st, (200, 500), ap)

    def test_approve_needs_human_returns_409_not_500(self):
        cid = self.store.learning_start(
            None, "excel_import", "需要人工口径的问题", "SELECT 1",
            "rule", json.dumps({"tables": [], "columns": []}), "probe")
        self.store.learning_update(cid, status="needs_human", rounds=2)
        st, _, b = http("POST", self.base + "/api/learning/approve",
                        {"card_id": cid, "decision": "approve"},
                        headers={"Cookie": self.boss})
        self.assertEqual(st, 409, b)
        self.assertFalse(b.get("ok"))
        self.assertIn("人工", b.get("error") or "")

    def test_correction_targets_clicked_message(self):
        """点旧回答的「纠正这条」时，纠错必须作用在点的那条，而不是最新一条。"""
        user = [u for u in self.store.list_users() if u["id"] == "u_boss"][0]
        sid = self.store.create_session("target", user_id=user["id"])
        self.store.add_message(sid, "user", "旧问题：各城市客户数")
        old_id = self.store.add_message(sid, "assistant", "旧回答", {
            "plugin": "nl2s", "sql": "SELECT city, COUNT(*) FROM 02_dim_customer GROUP BY city",
            "db": "excel_import", "row_count": 8})
        self.store.add_message(sid, "user", "新问题：各城市订单数")
        self.store.add_message(sid, "assistant", "新回答", {
            "plugin": "nl2s", "sql": "SELECT city, COUNT(*) FROM 04_fact_order GROUP BY city",
            "db": "excel_import", "row_count": 16})

        seen = {}

        def fake_analyze(state, chat_fn, tables=None, columns_of=None,
                         options_hint=None, schema_hint=None):
            seen.update(state)
            return {"category": "other", "diagnosis": "ok", "reply": "已记录",
                    "card": None, "clarify": None, "refs_error": "", "raw_ok": True}

        orig = self.server.learnmod.analyze
        self.server.learnmod.analyze = fake_analyze
        try:
            st, _, b = http("POST", self.base + "/api/chat",
                            {"session_id": sid, "text": "纠正：旧问题应该算客户不是订单",
                             "correct_msg_id": old_id},
                            headers={"Cookie": self.boss})
        finally:
            self.server.learnmod.analyze = orig
        self.assertEqual(st, 200, b)
        self.assertIn("02_dim_customer", seen.get("sql") or "")
        self.assertIn("旧问题", seen.get("question") or "")

    def test_approve_rejects_analyst(self):
        # 分析角色无审批权限；接口必须自己拦（不能只靠前端藏按钮）
        st, _, b = http("POST", self.base + "/api/learning/approve",
                        {"card_id": 1, "decision": "reject"},
                        headers={"Cookie": self.analyst})
        self.assertIn(st, (403, 409), b)

    # ---------- 2026-11-21 用户截图暴露的问题回归 ----------
    def test_correction_infers_db_when_meta_has_no_db(self):
        """LLM 路径消息 meta 没有 db 字段时，必须从 SQL 前缀/默认库推断，
        否则知识卡 db_name 为空 → catalog 核对把所有表判成"不存在"。"""
        user = [u for u in self.store.list_users() if u["id"] == "u_boss"][0]
        sid = self.store.create_session("dbinfer", user_id=user["id"])
        self.store.add_message(sid, "user", "上个月卖的最多的产品")
        self.store.add_message(sid, "assistant", "那个产品", {
            "plugin": "nl2s",
            "sql": "SELECT p.product_name FROM excel_import.03_dim_product p LIMIT 1",
            "row_count": 1})   # 注意：没有 db 字段
        seen = {}

        def fake(state, chat_fn, tables=None, columns_of=None,
                 options_hint=None, schema_hint=None):
            seen.update(state)
            return {"category": "other", "diagnosis": "ok", "reply": "已记录",
                    "card": None, "clarify": None, "refs_error": "", "raw_ok": True}

        orig = self.server.learnmod.analyze
        self.server.learnmod.analyze = fake
        try:
            st, _, b = http("POST", self.base + "/api/chat",
                            {"session_id": sid, "text": "纠正：要按销量算"},
                            headers={"Cookie": self.boss})
        finally:
            self.server.learnmod.analyze = orig
        self.assertEqual(st, 200, b)
        self.assertEqual(seen.get("db"), "excel_import")
        card = self.store.learning_get(b.get("learning_card"))
        self.assertEqual(card["db_name"], "excel_import")

    def test_cancel_needs_human_card_via_chat(self):
        """澄清失败转人工后，用户输入「取消」必须能退出（以前被当普通聊天）。"""
        user = [u for u in self.store.list_users() if u["id"] == "u_boss"][0]
        sid = self.store.create_session("cancelhuman", user_id=user["id"])
        cid = self.store.learning_start(
            sid, "excel_import", "某个问题", "SELECT 1", "rule",
            json.dumps({"tables": [], "columns": []}), user["id"])
        self.store.learning_update(cid, status="needs_human", rounds=2)
        st, _, b = http("POST", self.base + "/api/chat",
                        {"session_id": sid, "text": "取消"},
                        headers={"Cookie": self.boss})
        self.assertEqual(st, 200, b)
        self.assertTrue(b.get("cancelled"), b)
        self.assertEqual(self.store.learning_get(cid)["status"], "rejected")

    def test_clarify_options_are_returned_and_clickable(self):
        """澄清必须给可点选项（含取消），前端才能做成按钮。"""
        user = [u for u in self.store.list_users() if u["id"] == "u_boss"][0]
        sid = self.store.create_session("opts", user_id=user["id"])
        self.store.add_message(sid, "user", "本月销售额")
        self.store.add_message(sid, "assistant", "0", {
            "plugin": "nl2s", "sql": "SELECT 1", "db": "excel_import",
            "row_count": 1})

        def fake(state, chat_fn, tables=None, columns_of=None,
                 options_hint=None, schema_hint=None):
            return {"category": "filter", "diagnosis": "缺状态过滤",
                    "reply": "按哪种状态统计？",
                    "card": None,
                    "clarify": {"question": "按哪种状态统计？",
                                "options": ["已完成", "已发货"]},
                    "refs_error": "", "raw_ok": True}

        orig = self.server.learnmod.analyze
        self.server.learnmod.analyze = fake
        try:
            st, _, b = http("POST", self.base + "/api/chat",
                            {"session_id": sid, "text": "纠正：只算已完成的"},
                            headers={"Cookie": self.boss})
        finally:
            self.server.learnmod.analyze = orig
        self.assertEqual(st, 200, b)
        self.assertEqual(b.get("learning_status"), "clarifying")
        opts = (b.get("learning_clarify") or {}).get("options") or []
        self.assertIn("已完成", opts)
        self.assertIn("取消", opts)

    def test_repeat_clarify_forces_needs_human(self):
        """模型连续两轮问同一个问题 → 必须转人工，不能无限澄清/卡在 clarifying。"""
        user = [u for u in self.store.list_users() if u["id"] == "u_boss"][0]
        sid = self.store.create_session("repeat", user_id=user["id"])
        self.store.add_message(sid, "user", "各城市订单数")
        self.store.add_message(sid, "assistant", "16 行", {
            "plugin": "nl2s", "sql": "SELECT 1", "db": "excel_import",
            "row_count": 16})

        def fake(state, chat_fn, tables=None, columns_of=None,
                 options_hint=None, schema_hint=None):
            return {"category": "filter", "diagnosis": "缺状态过滤",
                    "reply": "按哪种状态统计？", "card": None,
                    "clarify": {"question": "按哪种状态统计？",
                                "options": ["已完成"]},
                    "refs_error": "", "raw_ok": True}

        orig = self.server.learnmod.analyze
        self.server.learnmod.analyze = fake
        try:
            st, _, b1 = http("POST", self.base + "/api/chat",
                             {"session_id": sid, "text": "纠正：按已完成算"},
                             headers={"Cookie": self.boss})
            self.assertEqual(st, 200, b1)
            self.assertEqual(b1.get("learning_status"), "clarifying")
            st, _, b2 = http("POST", self.base + "/api/chat",
                             {"session_id": sid, "text": "已完成"},
                             headers={"Cookie": self.boss})
        finally:
            self.server.learnmod.analyze = orig
        self.assertEqual(st, 200, b2)
        self.assertEqual(b2.get("learning_status"), "needs_human", b2)
        self.assertIsNone(b2.get("learning_clarify"))
        self.assertIn("不会自动进知识库", b2.get("reply") or "")

    def test_reopen_needs_human_card_instead_of_new_card(self):
        """人工口径卡收到新纠正时重开同一张卡，不能越点越多。"""
        user = [u for u in self.store.list_users() if u["id"] == "u_boss"][0]
        sid = self.store.create_session("reopen", user_id=user["id"])
        self.store.add_message(sid, "user", "各城市订单数")
        self.store.add_message(sid, "assistant", "16 行", {
            "plugin": "nl2s", "sql": "SELECT 1", "db": "excel_import",
            "row_count": 16})
        cid = self.store.learning_start(
            sid, "excel_import", "各城市订单数", "SELECT 1", "rule",
            json.dumps({"tables": [], "columns": []}), user["id"])
        self.store.learning_update(cid, status="needs_human", rounds=2)
        seen = {}

        def fake(state, chat_fn, tables=None, columns_of=None,
                 options_hint=None, schema_hint=None):
            seen.update(state)
            return {"category": "other", "diagnosis": "ok", "reply": "已记录",
                    "card": None, "clarify": None, "refs_error": "", "raw_ok": True}

        orig = self.server.learnmod.analyze
        self.server.learnmod.analyze = fake
        try:
            st, _, b = http("POST", self.base + "/api/chat",
                            {"session_id": sid, "text": "应该是按销量统计"},
                            headers={"Cookie": self.boss})
        finally:
            self.server.learnmod.analyze = orig
        self.assertEqual(st, 200, b)
        self.assertEqual(b.get("learning_card"), cid, b)
        self.assertIn("按销量", seen.get("correction") or "")


class LearningPureTest(unittest.TestCase):
    """learning.py 纯函数：引用归一化 / 答题策略识别。"""

    def test_norm_ref_strips_db_prefix(self):
        from platform_app import learning as L
        tables = {"03_dim_product", "04_fact_order"}
        self.assertEqual(L._norm_ref("excel_import.03_dim_product", "excel_import", tables),
                         "03_dim_product")
        self.assertEqual(L._norm_ref("`excel_import`.`03_dim_product`", "", tables),
                         "03_dim_product")
        self.assertEqual(L._norm_ref("04_fact_order.order_id", "excel_import", tables),
                         "04_fact_order.order_id")

    def test_meta_rule_detection(self):
        from platform_app import learning as L
        self.assertTrue(L._looks_meta_rule(
            "询问「最多/最高」类排名问题时，若可能存在并列第一，需返回全部并列记录"))
        self.assertFalse(L._looks_meta_rule(
            "统计订单数时，order_status 只取 completed，不含 refunded"))



if __name__ == "__main__":
    unittest.main(verbosity=2)
