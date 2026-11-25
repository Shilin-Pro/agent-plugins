# -*- coding: utf-8 -*-
"""结果校验（verify）回归。

背景（2026-11-24）：`empty_repair` 修不动空结果时会断言 `genuine_empty`
（"空是真没有数据"）。实测这个断言会误判：

    「家用电器有哪些」→ 模型 SQL 少了 parent_id 一层 → 0 行
    → 判 genuine_empty → 上层告诉用户「共 0 行」
    而「家用电器」是真实分类，下有 2 个子分类、共 4 个商品。

错的断言比不判更糟，它关闭了后续修复。本文件锁住三件事：
  1. 空结果的三种原因必须分开（无过滤 / 值不存在 / 值存在但查不出）；
  2. 截断、维度没分组、形状不匹配要能被识别；
  3. 正常结果不能误报（误报会让用户不信系统）。

跑法：
    python -m plugins.nl2s.tests.test_verify
"""
import os
import sys
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, ROOT)

from plugins.nl2s import verify as V          # noqa: E402


def codes(res):
    return [i["code"] for i in res["issues"]]


class EmptyAttributionTest(unittest.TestCase):
    """0 行的三种原因——混在一起就是 genuine_empty 那个坑。"""

    def test_no_filter(self):
        r = V.check("有哪些产品", "SELECT product_name FROM 03_dim_product LIMIT 100",
                    [], db="excel_import")
        self.assertIn("EMPTY_NO_FILTER", codes(r))
        self.assertTrue(r["blocked"])

    def test_value_missing(self):
        sql = ("SELECT p.product_name FROM 03_dim_product p "
               "JOIN 01_dim_category c ON p.category_id=c.category_id "
               "WHERE c.category_name = '家电' LIMIT 100")
        with mock.patch.object(V, "_distinct",
                               return_value=["家用电器", "手机数码"]):
            r = V.check("家电有哪些", sql, [], db="excel_import")
        self.assertIn("VALUE_MISSING", codes(r))
        self.assertIn("家电", r["summary"])
        self.assertIn("家用电器", r["summary"])       # 要给出真实取值
        self.assertTrue(r["blocked"])

    def test_structurally_empty_is_not_genuine_empty(self):
        """核心用例：值在库里存在，但结果为空 —— 不能说"没有数据"。"""
        sql = ("SELECT p.product_name FROM 03_dim_product p "
               "JOIN 01_dim_category c ON p.category_id=c.category_id "
               "WHERE c.category_name = '家用电器' LIMIT 100")
        with mock.patch.object(V, "_distinct",
                               return_value=["家用电器", "手机数码", "电脑办公"]):
            r = V.check("家用电器有哪些", sql, [], db="excel_import")
        self.assertIn("STRUCTURALLY_EMPTY", codes(r))
        self.assertNotIn("VALUE_MISSING", codes(r))
        hint = r["issues"][0]["hint"] + r["summary"]
        self.assertIn("不等于", r["summary"])          # 必须否定"没数据"
        # 只给方向，不指死一种成因（实测同一 code 背后至少三种原因）
        self.assertIn("互相矛盾", hint)
        self.assertIn("层级", hint)

    def test_like_wildcard_stripped(self):
        """LIKE '%电器%' 的 % 不是值的一部分，匹配时要去掉。"""
        sql = ("SELECT product_name FROM 03_dim_product p "
               "JOIN 01_dim_category c ON p.category_id=c.category_id "
               "WHERE c.category_name LIKE '%家用电器%'")
        with mock.patch.object(V, "_distinct", return_value=["家用电器"]):
            r = V.check("电器有哪些", sql, [], db="excel_import")
        self.assertIn("STRUCTURALLY_EMPTY", codes(r))


class TruncatedTest(unittest.TestCase):
    def test_hit_limit(self):
        r = V.check("有哪些产品", "SELECT product_name FROM 03_dim_product",
                    [{"n": i} for i in range(100)], max_rows=100)
        self.assertIn("TRUNCATED", codes(r))
        self.assertFalse(r["blocked"])                 # 只是可疑，不阻断

    def test_below_limit(self):
        r = V.check("有哪些产品", "SELECT product_name FROM 03_dim_product",
                    [{"n": i} for i in range(5)], max_rows=100)
        self.assertNotIn("TRUNCATED", codes(r))


class DimensionTest(unittest.TestCase):
    def _sem(self):
        return {"_dims": {"city": {"label": "城市",
                                   "synonyms": ["城市", "地区"]},
                          "brand": {"label": "品牌",
                                    "synonyms": ["品牌"]}}}

    def test_group_missing(self):
        """问「每个城市」但 SQL 没 GROUP BY —— 拿到的是全局汇总。"""
        r = V.check("每个城市有多少订单",
                    "SELECT COUNT(*) FROM 04_fact_order",
                    [{"n": 1}], sem=self._sem())
        self.assertIn("DIM_MISSING", codes(r))

    def test_group_present(self):
        r = V.check("每个城市有多少订单",
                    "SELECT receiver_city, COUNT(*) FROM 04_fact_order "
                    "GROUP BY receiver_city",
                    [{"city": "深圳", "n": 1}], sem=self._sem())
        self.assertNotIn("DIM_MISSING", codes(r))

    def test_no_dim_in_question(self):
        """问题没提维度，不该报。"""
        r = V.check("一共有多少订单", "SELECT COUNT(*) FROM 04_fact_order",
                    [{"n": 42}], sem=self._sem())
        self.assertNotIn("DIM_MISSING", codes(r))


class ShapeTest(unittest.TestCase):
    def test_scalar_question_multi_rows(self):
        """问总数，却给了明细 SQL（没聚合）—— 真实踩过的形状错误。"""
        r = V.check("一共有多少订单",
                    "SELECT order_id FROM 04_fact_order LIMIT 100",
                    [{"order_id": i} for i in range(5)])
        self.assertIn("SHAPE_SCALAR", codes(r))

    def test_grouped_scalar_not_flagged(self):
        """「每个城市有多少订单」含"多少"但按维度分组，多行才对。"""
        r = V.check("每个城市有多少订单",
                    "SELECT receiver_city, COUNT(*) FROM 04_fact_order "
                    "GROUP BY receiver_city",
                    [{"city": "深圳", "n": 1}, {"city": "广州", "n": 2}])
        self.assertNotIn("SHAPE_SCALAR", codes(r))

    def test_list_question_single_agg(self):
        r = V.check("退款有哪些类型",
                    "SELECT COUNT(*) FROM 08_fact_refund",
                    [{"n": 3}])
        self.assertIn("SHAPE_LIST", codes(r))

    def test_both_markers_skip(self):
        """「有哪些，分别多少」两种标记都有，不判形状。"""
        r = V.check("各城市有哪些订单，分别多少",
                    "SELECT receiver_city, COUNT(*) FROM 04_fact_order "
                    "GROUP BY receiver_city",
                    [{"city": "深圳", "n": 1}, {"city": "广州", "n": 2}])
        self.assertNotIn("SHAPE_SCALAR", codes(r))


class NoFalsePositiveTest(unittest.TestCase):
    """正常结果不能误报——误报会让用户不信系统。"""

    def test_normal(self):
        sql = ("SELECT receiver_city, COUNT(*) AS n FROM 04_fact_order "
               "GROUP BY receiver_city ORDER BY n DESC LIMIT 100")
        rows = [{"receiver_city": "深圳", "n": 12},
                {"receiver_city": "广州", "n": 8}]
        r = V.check("每个城市有多少订单", sql, rows, max_rows=100)
        self.assertEqual(r["issues"], [])
        self.assertEqual(r["summary"], "")
        self.assertFalse(r["blocked"])

    def test_verify_error_does_not_raise(self):
        """校验自己崩了也不能拖垮主链路。"""
        with mock.patch.object(V, "_check_empty", side_effect=RuntimeError("boom")):
            r = V.check("x", "SELECT 1", [])
        self.assertIn("VERIFY_ERROR", codes(r))
        self.assertFalse(r["blocked"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
