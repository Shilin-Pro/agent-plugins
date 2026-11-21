# -*- coding: utf-8 -*-
"""本库特有规则：生成 → 程序核对 → 另一个 LLM 复核。

为什么要两道关
--------------
让 LLM 从结构里"总结规则"，最常见的翻车不是文笔，是**编引用**：
规则里写 `orders.status = 'paid'`，可这个库根本没有 orders 表，
或者 status 实际叫 order_status。这种规则一旦进向量库，
每轮检索都会把它喂给生成模型，错误被放大成"看起来很有依据"的错误 SQL。

所以：
  1. 程序核对引用（零成本、确定性）——表/列必须真实存在
  2. 换一个提示词的 LLM 复核（语义层）——是否与结构矛盾、是否空泛

测试全部用假 core，不连真实模型。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.e2s import catalog as cat  # noqa: E402

SCHEMA = {
    "04_fact_order": {
        "rows": 20,
        "cols": [
            {"name": "order_id", "dtype": "INT", "enum": []},
            {"name": "customer_id", "dtype": "INT", "enum": []},
            {"name": "order_status", "dtype": "VARCHAR(32)",
             "enum": ["completed", "shipped", "refunded"]},
            {"name": "is_deleted", "dtype": "INT", "enum": [0, 1]},
        ],
    },
    "02_dim_customer": {
        "rows": 20,
        "cols": [{"name": "customer_id", "dtype": "INT", "enum": []}],
    },
}


class FakeCore(object):
    """只实现 catalog 用到的那几个方法。"""

    LLM_CONFIG = {"model": "fake"}

    def __init__(self, replies, available=True):
        self.replies = list(replies)
        self.available = available

    def llm_available(self):
        return self.available

    def _call_llm(self, msgs, timeout=None):
        if not self.replies:
            raise RuntimeError("没有更多假回复")
        return self.replies.pop(0)

    @staticmethod
    def _extract_json(text):
        i, j = text.find("{"), text.rfind("}")
        if i < 0 or j < 0:
            return None
        try:
            return json.loads(text[i:j + 1])
        except ValueError:
            return None


class RuleRefsTest(unittest.TestCase):
    def test_valid_rule_passes(self):
        r = {"id": "r1", "text": "订单与客户按 customer_id 关联",
             "tables": ["04_fact_order", "02_dim_customer"],
             "columns": ["04_fact_order.customer_id"]}
        self.assertEqual(cat.rule_refs_error(r, SCHEMA), "")

    def test_fake_table_dropped(self):
        r = {"id": "r1", "text": "x", "tables": ["orders"], "columns": []}
        self.assertIn("orders", cat.rule_refs_error(r, SCHEMA))

    def test_fake_column_dropped(self):
        r = {"id": "r1", "text": "x", "tables": [],
             "columns": ["04_fact_order.status"]}
        self.assertIn("status", cat.rule_refs_error(r, SCHEMA))

    def test_bare_column_must_exist_somewhere(self):
        ok = {"id": "r1", "text": "x", "columns": ["order_status"]}
        bad = {"id": "r2", "text": "x", "columns": ["nope_col"]}
        self.assertEqual(cat.rule_refs_error(ok, SCHEMA), "")
        self.assertIn("nope_col", cat.rule_refs_error(bad, SCHEMA))

    def test_empty_text_rejected(self):
        self.assertTrue(cat.rule_refs_error({"id": "r", "text": "  "}, SCHEMA))


class ReviewTest(unittest.TestCase):
    def test_program_check_runs_without_llm(self):
        core = FakeCore([], available=False)
        rules = [{"id": "r1", "text": "排除 is_deleted=1",
                  "tables": ["04_fact_order"], "columns": []},
                 {"id": "r2", "text": "x", "tables": ["ghost"], "columns": []}]
        kept, dropped = cat.review_rules(rules, SCHEMA, core)
        self.assertEqual([r["id"] for r in kept], ["r1"])
        self.assertEqual(dropped[0]["id"], "r2")

    def test_second_llm_can_drop(self):
        reply = json.dumps({"drop": [{"id": "r2", "why": "与结构矛盾"}],
                            "keep": ["r1"]}, ensure_ascii=False)
        core = FakeCore([reply])
        rules = [{"id": "r1", "text": "按 customer_id 关联", "tables": [], "columns": []},
                 {"id": "r2", "text": "订单状态只有两种", "tables": [], "columns": []}]
        kept, dropped = cat.review_rules(rules, SCHEMA, core)
        self.assertEqual([r["id"] for r in kept], ["r1"])
        self.assertIn("复核不通过", dropped[0]["why"])

    def test_review_unparsable_keeps_program_passed(self):
        core = FakeCore(["我看不懂"])
        rules = [{"id": "r1", "text": "x", "tables": [], "columns": []}]
        kept, dropped = cat.review_rules(rules, SCHEMA, core)
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, [])

    def test_review_llm_error_keeps_program_passed(self):
        core = FakeCore([], available=True)     # 调用时抛异常
        rules = [{"id": "r1", "text": "x", "tables": [], "columns": []}]
        kept, dropped = cat.review_rules(rules, SCHEMA, core)
        self.assertEqual(len(kept), 1)


class RuleChunksTest(unittest.TestCase):
    def test_rules_become_chunks(self):
        chunks = cat.build_chunks("d", SCHEMA, {}, semantics=None,
                                  index_tables=[], rules=[
                                      {"id": "r1", "text": "退款单不计入销售额",
                                       "tables": ["04_fact_order"], "columns": []}])
        kinds = [c["kind"] for c in chunks]
        self.assertIn("rule", kinds)
        rule = [c for c in chunks if c["kind"] == "rule"][0]
        self.assertIn("退款单不计入销售额", rule["text"])
        self.assertIn("04_fact_order", rule["text"])

    def test_no_rules_no_rule_chunk(self):
        chunks = cat.build_chunks("d", SCHEMA, {}, rules=None)
        self.assertNotIn("rule", [c["kind"] for c in chunks])


if __name__ == "__main__":
    unittest.main(verbosity=2)
