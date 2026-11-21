# -*- coding: utf-8 -*-
"""缓存安全回归：不同月份/不同数值不能互相命中。

用户故事：
  「2026年1月下的订单有多少」沉淀后，再问「2026年2月下的订单有多少」
  必须重新查（1 月 5 单 / 2 月 4 单），不能命中 1 月的 SQL 返回 5。
  同月份的同义问法仍应命中，缓存不能被修坏。
"""
import os
import shutil
import tempfile
import unittest

from platform_app.qcache import QueryCache, normalize, normalize_syn
from platform_app.store import Store


class CacheTimeTest(unittest.TestCase):
    def test_different_months_have_different_features(self):
        a = normalize_syn("2026年1月下的订单有多少")
        b = normalize_syn("2026年2月下的订单有多少")
        self.assertNotEqual(a, b)
        self.assertIn("2026年1月", a)
        self.assertIn("2026年2月", b)

    def test_same_month_synonym_still_matches(self):
        a = normalize_syn("2026年1月下的订单有多少")
        b = normalize_syn("2026年1月订单总数")
        self.assertEqual(a, b)

    def test_lookup_does_not_cross_months(self):
        tmp = tempfile.mkdtemp(prefix="team_cache_")
        try:
            st = Store(os.path.join(tmp, "t.db"))
            q = "2026年1月下的订单有多少"
            st.add_query_pattern(
                q, normalize(q), "excel_import",
                "SELECT COUNT(*) FROM `excel_import`.`04_fact_order` "
                "WHERE order_time >= '2026-01-01' AND order_time < '2026-02-01'",
                ["04_fact_order"], "nl2s", 1, "test", "fp_jan", "v1", "")
            qc = QueryCache(st)

            pat, how = qc.lookup(q, "excel_import")
            self.assertIsNotNone(pat, "同问题必须命中")
            self.assertIn(how, ("exact", "syn"))

            pat2, how2 = qc.lookup("2026年2月下的订单有多少", "excel_import")
            self.assertIsNone(pat2, "跨月不应命中：how=%s" % how2)

            pat3, how3 = qc.lookup("2026年1月订单总数", "excel_import")
            self.assertIsNotNone(pat3, "同月同义问法应命中：how=%s" % how3)
            st.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
