# -*- coding: utf-8 -*-
"""缓存质量回归：能跑 ≠ 口径对；坏 SQL 不允许沉淀，坏模式启动时失效。

截图问题「最近什么产品卖的最多」曾命中缓存：
  SELECT product_name, COUNT(*) FROM 03_dim_product GROUP BY product_name
  —— 数的是商品行数，没有销量事实表，也没有“最近”时间过滤，
  返回了测试商品「团队验收商品 18」。
"""
import os
import shutil
import tempfile
import unittest

from platform_app.qcache import QueryCache, cache_eligible
from platform_app.store import Store

os.environ.setdefault("NL2S_FAQ_RAG", "0")

BAD_Q = "最近什么产品卖的最多"
BAD_SQL = ("SELECT product_name, COUNT(*) AS sales_count FROM "
           "`excel_import`.`03_dim_product` WHERE status='on_sale' "
           "GROUP BY product_name ORDER BY sales_count DESC LIMIT 1")
GOOD_SQL = ("SELECT p.product_name, SUM(oi.quantity) AS qty FROM "
            "excel_import.05_fact_order_item oi "
            "JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id "
            "JOIN excel_import.04_fact_order o ON oi.order_id=o.order_id "
            "WHERE o.order_time >= (SELECT DATE_SUB(MAX(order_time), INTERVAL 30 DAY) "
            "FROM excel_import.04_fact_order) "
            "GROUP BY p.product_name ORDER BY qty DESC LIMIT 1")


class CacheQualityTest(unittest.TestCase):
    def test_sales_without_item_fact_is_rejected(self):
        ok, why = cache_eligible(BAD_Q, BAD_SQL)
        self.assertFalse(ok)
        self.assertEqual(why, "sales_question_without_item_fact")

    def test_relative_time_now_is_rejected(self):
        sql = GOOD_SQL.replace(
            "(SELECT DATE_SUB(MAX(order_time), INTERVAL 30 DAY) FROM excel_import.04_fact_order)",
            "DATE_SUB(NOW(), INTERVAL 30 DAY)")
        ok, why = cache_eligible(BAD_Q, sql)
        self.assertFalse(ok)
        self.assertEqual(why, "relative_time_not_anchored_to_data")

    def test_anchored_relative_time_is_allowed(self):
        ok, why = cache_eligible(BAD_Q, GOOD_SQL)
        self.assertTrue(ok, why)

    def test_audit_invalidates_existing_bad_pattern(self):
        tmp = tempfile.mkdtemp(prefix="team_cache_quality_")
        try:
            st = Store(os.path.join(tmp, "t.db"))
            from platform_app.qcache import normalize
            st.add_query_pattern(BAD_Q, normalize(BAD_Q), "excel_import",
                                 BAD_SQL, ["03_dim_product"], "nl2s", 0, "test",
                                 "fp_bad", "v1", "boss")
            qc = QueryCache(st)
            self.assertIsNotNone(qc.lookup(BAD_Q, "excel_import", scope="boss")[0])
            self.assertEqual(qc.audit_ineligible(), 1)
            self.assertIsNone(qc.lookup(BAD_Q, "excel_import", scope="boss")[0])
            st.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_summary_prompt_handles_top1(self):
        # Top1 结果只有一行是正常的，总结不应说“无法判断”。
        from orchestrator.router import SUMMARY_SYSTEM
        self.assertIn("只有 1 行", SUMMARY_SYSTEM)

    def test_faq_relative_time_variant_hits(self):
        from plugins.nl2s import faq
        fh = faq.lookup(BAD_Q, "excel_import")
        terms = [h.get("term") or "" for h in (fh.get("hits") or [])]
        self.assertTrue(any("相对时间" in t for t in terms), terms)


if __name__ == "__main__":
    unittest.main(verbosity=2)
