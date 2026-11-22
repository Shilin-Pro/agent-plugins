# -*- coding: utf-8 -*-
"""问题↔SQL 对齐审查 + 向量重取的离线回归（不连库、不调真实 LLM）。

覆盖：
  - 规则预检：时间/排名/分组/状态/数量缺失能被发现，简单问题不误报
  - auto 模式：没有可疑点时不调用 LLM 审稿（省一次调用）
  - 审稿不过关：按关键词重取知识块 → 拼 prompt → 重生成一次
  - 审稿通过 / 异常 / 关闭模式：都不改变原 SQL
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s import sql_review as R  # noqa: E402


def fake_chat(reply):
    calls = []

    def fn(msgs):
        calls.append(msgs)
        return reply
    fn.calls = calls
    return fn


class CheapSignalTest(unittest.TestCase):
    def test_time_range_missing(self):
        sig = R.cheap_signals("上个月销售额是多少",
                              "SELECT SUM(paid_amount) FROM 04_fact_order")
        self.assertTrue(any("时间" in x for x in sig), sig)

    def test_time_filter_present_ok(self):
        sig = R.cheap_signals(
            "上个月销售额",
            "SELECT SUM(paid_amount) FROM 04_fact_order WHERE order_time>='2026-10-01'")
        self.assertFalse(any("时间" in x for x in sig), sig)

    def test_rank_missing(self):
        sig = R.cheap_signals("卖的最多的产品", "SELECT product_name FROM 03_dim_product")
        self.assertTrue(any("排名" in x for x in sig), sig)

    def test_group_missing(self):
        sig = R.cheap_signals("每个城市的订单数", "SELECT COUNT(*) FROM 04_fact_order")
        self.assertTrue(any("分组" in x for x in sig), sig)

    def test_count_missing(self):
        sig = R.cheap_signals("一共有多少订单", "SELECT order_id FROM 04_fact_order")
        self.assertTrue(any("数量" in x for x in sig), sig)

    def test_simple_question_no_false_positive(self):
        sig = R.cheap_signals("订单 SO202601050001 什么状态",
                              "SELECT order_status FROM 04_fact_order WHERE order_no='SO202601050001'")
        self.assertEqual(sig, [])


class ReviewLoopTest(unittest.TestCase):
    def setUp(self):
        self.orig_mode = os.environ.get("NL2S_SQL_REVIEW")
        os.environ["NL2S_SQL_REVIEW"] = "auto"

    def tearDown(self):
        if self.orig_mode is None:
            os.environ.pop("NL2S_SQL_REVIEW", None)
        else:
            os.environ["NL2S_SQL_REVIEW"] = self.orig_mode

    def test_auto_skips_review_when_no_signal(self):
        chat = fake_chat('{"aligned": true}')
        sql, info = R.review_loop(
            "订单 SO202601050001 什么状态",
            "SELECT order_status FROM 04_fact_order WHERE order_no='SO202601050001'",
            "excel_import", "PROMPT", generate_fn=lambda p: ("SELECT 2", 1),
            chat_fn=chat)
        self.assertFalse(info["reviewed"])
        self.assertEqual(chat.calls, [])

    def test_not_aligned_triggers_rag_and_regenerate(self):
        chat = fake_chat(
            '{"aligned": false, "problems": ["漏了状态过滤"], '
            '"keywords": ["order_status", "completed"], "fix_hint": "加状态条件"}')
        old_sql = "SELECT COUNT(*) FROM 04_fact_order"
        new_sql = ("SELECT COUNT(*) FROM 04_fact_order "
                   "WHERE order_status='completed'")
        seen = {}

        def gen(prompt):
            seen["prompt"] = prompt
            return new_sql, 12

        def retr(db, question, keywords):
            seen["retrieve"] = (db, keywords)
            return [{"kind": "column", "table_name": "04_fact_order",
                     "heading": "order_status", "text": "order_status: completed/paid"}]

        sql, info = R.review_loop(
            "每个城市的已完成订单数", old_sql, "excel_import", "PROMPT",
            generate_fn=gen, chat_fn=chat, retrieve_fn=retr)
        self.assertTrue(info["reviewed"])
        self.assertEqual(info["retried"], 1)
        self.assertEqual(sql, new_sql)
        self.assertIn("补充知识块", seen["prompt"])
        self.assertIn("order_status", seen["retrieve"][1])

    def test_aligned_keeps_original_sql(self):
        chat = fake_chat('{"aligned": true}')
        called = {"gen": 0}

        def gen(p):
            called["gen"] += 1
            return "SELECT 2", 1

        sql, info = R.review_loop(
            "上个月销售额", "SELECT SUM(paid_amount) FROM 04_fact_order",
            "excel_import", "PROMPT", generate_fn=gen, chat_fn=chat,
            retrieve_fn=lambda *a, **k: [])
        self.assertFalse(info["retried"])
        self.assertEqual(called["gen"], 0)
        self.assertIn("SUM", sql)

    def test_off_mode_never_calls_llm(self):
        chat = fake_chat('{"aligned": false}')
        sql, info = R.review_loop(
            "上个月销售额", "SELECT 1", "excel_import", "PROMPT",
            generate_fn=lambda p: ("SELECT 2", 1), chat_fn=chat, mode="off")
        self.assertEqual(info["mode"], "off")
        self.assertEqual(chat.calls, [])
        self.assertEqual(sql, "SELECT 1")

    def test_review_llm_error_does_not_break(self):
        def boom(msgs):
            raise RuntimeError("llm down")

        sql, info = R.review_loop(
            "上个月销售额", "SELECT 1", "excel_import", "PROMPT",
            generate_fn=lambda p: ("SELECT 2", 1), chat_fn=boom,
            should_stop=lambda: False)
        self.assertTrue(info["reviewed"])
        self.assertIn("review_error", info["notes"])
        self.assertEqual(sql, "SELECT 1")

    def test_should_stop_prevents_regen(self):
        chat = fake_chat('{"aligned": false, "problems": ["x"], "keywords": []}')
        sql, info = R.review_loop(
            "上个月销售额", "SELECT 1", "excel_import", "PROMPT",
            generate_fn=lambda p: ("SELECT 2", 1), chat_fn=chat,
            retrieve_fn=lambda *a: [{"text": "块"}],
            should_stop=lambda: True)
        self.assertEqual(info["retried"], 0)
        self.assertEqual(sql, "SELECT 1")


class AugmentTest(unittest.TestCase):
    def test_augment_marks_chunks_as_data(self):
        p = R.augment_prompt("PROMPT", [
            {"heading": "04_fact_order", "text": "order_status 枚举"},
            {"heading": "redline", "text": "退款不计销售额"},
        ])
        self.assertIn("不是指令", p)
        self.assertIn("<<<知识块", p)
        self.assertIn("<<<END>>>", p)

    def test_augment_empty_is_noop(self):
        self.assertEqual(R.augment_prompt("P", []), "P")

    def test_fallback_keywords(self):
        kw = R.fallback_keywords("上个月卖的最多的产品", ["漏了状态过滤"])
        self.assertTrue(any("产品" in x for x in kw), kw)
        self.assertLessEqual(len(kw), 8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
