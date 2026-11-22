# -*- coding: utf-8 -*-
"""粒度守卫：订单级 SUM 不能按明细维度拆（离线，不连库）。

背景（2026-11-22）：`paid_sales` 声明了 brand/category 维度，
render 拼出 `SUM(o.paid_amount) + JOIN 明细`，同一订单按明细行重复计数
（Apple 9097 → 14796，虚高 63%），能跑、不报错、行数也对。
这里钉死三件事：
  1. 订单级 SUM/AVG + 明细 JOIN → 必须识别为 fanout；
  2. 行级表达式（SUM(oi.line_amount)）/ COUNT(DISTINCT) → 不误报；
  3. 有 split_metric 且同源同维度 → 允许切换；否则只能 skip。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s import metrics as M  # noqa: E402

SEM = {
    "db": "demo",
    "source": {"table": "04_fact_order", "alias": "o", "time_column": "order_time"},
    "joins": {
        "oi": "JOIN 05_fact_order_item oi ON o.order_id = oi.order_id",
        "c": "JOIN 02_dim_customer c ON o.customer_id = c.customer_id",
    },
    "join_order": ["c", "oi"],
}

D_BRAND = {"key": "brand", "expr": "p.brand", "use": ["oi", "p"]}
D_CITY = {"key": "city", "expr": "o.receiver_city", "use": []}
D_LEVEL = {"key": "member_level", "expr": "c.member_level", "use": ["c"]}


class FanoutDetectTest(unittest.TestCase):
    def test_order_grain_sum_with_detail_join(self):
        m = {"key": "paid_sales", "base": "04_fact_order o",
             "expr": "ROUND(COALESCE(SUM(o.paid_amount), 0), 2)"}
        self.assertEqual(M._fanout_dims(SEM, m, [D_BRAND]), ["brand"])

    def test_nested_coalesce_sum_still_detected(self):
        m = {"key": "x", "base": "04_fact_order o",
             "expr": "SUM(COALESCE(o.paid_amount, 0))"}
        self.assertEqual(M._fanout_dims(SEM, m, [D_BRAND]), ["brand"])

    def test_line_grain_sum_not_flagged(self):
        """SUM(oi.line_amount) 本来就按行算，JOIN 明细不会放大。"""
        m = {"key": "gmv", "base": "04_fact_order o",
             "expr": "ROUND(COALESCE(SUM(oi.line_amount), 0), 2)"}
        self.assertEqual(M._fanout_dims(SEM, m, [D_BRAND]), [])

    def test_count_distinct_not_flagged(self):
        m = {"key": "order_count", "base": "04_fact_order o",
             "expr": "COUNT(DISTINCT o.order_id)"}
        self.assertEqual(M._fanout_dims(SEM, m, [D_BRAND]), [])

    def test_dim_join_not_flagged(self):
        """维表 JOIN（N:1）不会放大。"""
        m = {"key": "paid_sales", "base": "04_fact_order o",
             "expr": "SUM(o.paid_amount)"}
        self.assertEqual(M._fanout_dims(SEM, m, [D_LEVEL, D_CITY]), [])

    def test_split_only_when_compatible(self):
        m = {"key": "paid_sales", "base": "04_fact_order o",
             "expr": "SUM(o.paid_amount)", "dims": ["brand", "city"]}
        ok = {"key": "gmv", "base": "04_fact_order o",
              "expr": "SUM(oi.line_amount)", "dims": ["brand", "city"]}
        bad_dim = {"key": "gmv", "base": "04_fact_order o",
                   "expr": "SUM(oi.line_amount)", "dims": ["city"]}
        bad_src = {"key": "gmv", "base": "03_dim_product p",
                   "expr": "SUM(oi.line_amount)", "dims": ["brand", "city"]}
        filters = []
        self.assertTrue(M._can_split_to(SEM, m, ok, [D_BRAND], filters))
        self.assertFalse(M._can_split_to(SEM, m, bad_dim, [D_BRAND], filters))
        self.assertFalse(M._can_split_to(SEM, m, bad_src, [D_BRAND], filters))
        self.assertFalse(M._can_split_to(SEM, m, m, [D_BRAND], filters))


if __name__ == "__main__":
    unittest.main(verbosity=2)
