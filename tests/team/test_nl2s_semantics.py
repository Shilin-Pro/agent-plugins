# -*- coding: utf-8 -*-
"""nl2s 语义回归：空结果修复不能吞掉合法聚合；术语表要覆盖商品金额与分类上卷。

用户故事：
  1. 「2026年1月下的订单有多少」SQL 带时间过滤、库里有 5 单，必须返回 5，
     不能被“疑似全表总数”质询误判后清空；
  2. 「评分低于3分的评价有多少条」SQL 带数值过滤、库里有 2 条，必须返回 2；
  3. 只有 is_deleted=0 的全表总数，遇到「iPhone 卖了多少」仍应触发质询；
  4. 商品级销售额用明细行金额、一级分类统计要沿 parent_id 上卷（术语表约束）。
"""
import os
import unittest
from unittest import mock

from tests.team.helpers import env

# 这些用例只验证确定性 SQL/guard/prompt；关闭 FAQ RAG，避免测试依赖 Ollama
# 或在 CI 上因本地向量服务慢而挂住（FAQ 精确层仍开启）。
os.environ.setdefault("NL2S_FAQ_RAG", "0")

DB = "excel_import"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CATALOG = os.path.join(ROOT, "data", "catalog")

JAN_SQL = ("SELECT COUNT(*) FROM `excel_import`.`04_fact_order` "
           "WHERE order_time >= '2026-01-01 00:00:00' "
           "AND order_time < '2026-02-01 00:00:00' AND is_deleted = 0 LIMIT 10")
RATING_SQL = ("SELECT COUNT(*) FROM `excel_import`.`09_fact_review` "
              "WHERE rating < 3 LIMIT 1")
BARE_SQL = ("SELECT COUNT(*) FROM `excel_import`.`03_dim_product` "
            "WHERE is_deleted = 0 LIMIT 1")


class EmptyRepairGuardTest(unittest.TestCase):
    def test_date_filter_is_not_suspicious_total(self):
        from plugins.nl2s import empty_repair
        self.assertFalse(empty_repair.suspicious_total(
            JAN_SQL, "2026年1月下的订单有多少", DB))

    def test_numeric_filter_is_not_suspicious_total(self):
        from plugins.nl2s import empty_repair
        self.assertFalse(empty_repair.suspicious_total(
            RATING_SQL, "评分低于3分的评价有多少条", DB))

    def test_group_by_is_not_suspicious(self):
        from plugins.nl2s import empty_repair
        sql = ("SELECT oi.product_id, COUNT(DISTINCT r.refund_id) AS n "
               "FROM `excel_import`.`05_fact_order_item` oi "
               "LEFT JOIN `excel_import`.`08_fact_refund` r "
               "ON oi.order_item_id = r.order_item_id "
               "GROUP BY oi.product_id LIMIT 1")
        self.assertFalse(empty_repair.suspicious_total(
            sql, "退货率最高的商品", DB))

    def test_bare_total_with_entity_is_still_suspicious(self):
        from plugins.nl2s import empty_repair
        self.assertTrue(empty_repair.suspicious_total(
            BARE_SQL, "iPhone 卖了多少件", DB))

    def test_guard_allows_recursive_cte(self):
        from plugins.nl2s import guard
        sql = ("WITH RECURSIVE t AS (SELECT category_id, parent_id "
               "FROM `excel_import`.`01_dim_category` WHERE category_level=1 "
               "UNION ALL SELECT c.category_id,c.parent_id FROM "
               "`excel_import`.`01_dim_category` c JOIN t ON c.parent_id=t.category_id) "
               "SELECT t.category_id, COUNT(*) FROM t JOIN "
               "`excel_import`.`03_dim_product` p ON p.category_id=t.category_id "
               "GROUP BY t.category_id LIMIT 100")
        out, err = guard.guard_sql(sql, 100, allowed_dbs=["excel_import"])
        self.assertIsNone(err, out)

    def test_guard_still_rejects_cte_on_other_db(self):
        from plugins.nl2s import guard
        sql = ("WITH RECURSIVE t AS (SELECT 1 AS id) "
               "SELECT * FROM `other_db`.`salary` JOIN t ON 1=1 LIMIT 10")
        out, err = guard.guard_sql(sql, 100, allowed_dbs=["excel_import"])
        self.assertEqual(err, "SQL_UNSAFE", out)

    def test_faq_irrelevant_keyword_not_injected(self):
        # 关键词兜底阈值过低时会把「成交订单」条款注入分类题，
        # 挤掉 product 表并触发 NO_SQL。
        from plugins.nl2s import faq
        fh = faq.lookup("一级分类下各有多少商品", DB)
        terms = [h.get("term") or "" for h in (fh.get("hits") or [])]
        self.assertFalse(any("成交订单" in t for t in terms), terms)

    def test_prompt_uses_real_db_not_placeholder(self):
        from plugins.nl2s import plugin
        prompt, _meta = plugin.run_prompt(
            "一级分类下各有多少商品", CATALOG, DB,
            ["01_dim_category", "03_dim_product"], [], 100)
        self.assertIn("`excel_import`", prompt)
        self.assertNotIn("`db`", prompt)

    def test_glossary_covers_product_amount_and_category_rollup(self):
        from plugins.nl2s import selector
        gl = selector.load_glossary(CATALOG, DB)
        sales = [g for g in gl if "销售额" in g["terms"]]
        self.assertTrue(sales, "缺少销售额术语")
        self.assertIn("line_amount", " ".join(g["formula"] for g in sales))
        cats = [g for g in gl if "一级分类" in g["terms"]]
        self.assertTrue(cats, "缺少一级分类术语")
        formula = " ".join(g["formula"] for g in cats)
        self.assertIn("parent_id", formula)
        self.assertIn("category_level", formula)


class EmptyRepairEndToEndTest(unittest.TestCase):
    """真实 MySQL：用假 generate_sql 固定 SQL，验证结果不再被清空。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("PYTHONIOENCODING", "utf-8")

    def _run(self, question, sql, expect_value):
        from plugins.nl2s import plugin
        called = {"attempt": 0}

        def fake_gen(prompt, timeout_s=60):
            return sql, 1

        def fake_attempt(*a, **k):
            called["attempt"] += 1
            return {"action": "no_such_entity", "sql": None,
                    "note": "模拟旧逻辑：误判后丢弃结果"}

        ctx = {"data_dir": os.path.join(ROOT, "data"), "catalog_dir": CATALOG,
               "timeout_s": 60, "dry_run": False}
        with mock.patch.object(plugin, "generate_sql", fake_gen), \
                mock.patch.object(plugin.empty_repair, "attempt", fake_attempt):
            env_out = plugin.run({"db": DB, "question": question,
                                  "max_rows": 100}, dict(ctx))
        self.assertTrue(env_out.get("ok"), env_out)
        data = env_out.get("data") or {}
        self.assertEqual(called["attempt"], 0,
                         "合法过滤条件不应触发空结果修复")
        self.assertEqual(data.get("row_count"), 1, data)
        rows = data.get("rows") or []
        self.assertTrue(rows, data)
        self.assertEqual(int(list(rows[0].values())[0]), expect_value, rows)

    def test_jan_count_not_wiped(self):
        self._run("2026年1月下的订单有多少", JAN_SQL, 5)

    def test_rating_count_not_wiped(self):
        self._run("评分低于3分的评价有多少条", RATING_SQL, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
