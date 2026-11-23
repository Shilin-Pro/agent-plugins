# -*- coding: utf-8 -*-
"""catalog 新鲜度校验器自测（离线，不连库）。

为什么这条要测
--------------
catalog 是 e2s 的一次性生成物，却当 nl2s 的字段白名单用。它过期时**不会报错**，
只会让模型按错的枚举回答。所以校验器本身必须：
  1. 抓得到「枚举不全」（catalog 2 值、真实 7 值）——这是本次审计发现的真实问题；
  2. 不误报 e2s 内部列（_id/_imported_at）和编码类字段（refund_no 这类业务主键）；
  3. 连不上库时"跳过"而不是"失败"（不确定 ≠ 漂移）。
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s import catalog_fresh as F  # noqa: E402

MD = """## %s

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| order_id | INT | 主键 |  |
| order_status | VARCHAR(32) | 状态 | completed / cancelled |
| refund_no | VARCHAR(32) | 退款单号 | REF001 / REF002 |
"""


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="catalog_fresh_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        d = os.path.join(self.tmp, "db1")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "04_fact_order.md"), "w",
                  encoding="utf-8") as f:
            f.write(MD % "04_fact_order")
        import json
        with open(os.path.join(d, "_index.json"), "w", encoding="utf-8") as f:
            json.dump({"tables": [{"name": "04_fact_order"}]}, f)

    def _check(self, real_tables, real_cols, distinct):
        return F.check_db(
            "db1", self.tmp,
            real_fn=lambda db: (real_tables, real_cols),
            distinct_fn=lambda db, t, c: distinct.get((t, c)))

    # ---------- 正常 ----------
    def test_fresh_catalog_is_ok(self):
        r = self._check({"04_fact_order"},
                        {"04_fact_order": {"order_id", "order_status", "refund_no"}},
                        {("04_fact_order", "order_status"): {"completed", "cancelled"}})
        self.assertTrue(r["ok"], r)

    # ---------- 枚举不全（真实问题）----------
    def test_incomplete_enum_detected(self):
        r = self._check({"04_fact_order"},
                        {"04_fact_order": {"order_id", "order_status", "refund_no"}},
                        {("04_fact_order", "order_status"):
                         {"completed", "cancelled", "shipped", "paid", "refunded"}})
        self.assertFalse(r["ok"], r)
        self.assertEqual(len(r["incomplete_enums"]), 1, r)
        bad = r["incomplete_enums"][0]
        self.assertEqual(bad["column"], "order_status")
        self.assertIn("shipped", bad["db_only_values"])

    def test_enum_fully_wrong_detected(self):
        r = self._check({"04_fact_order"},
                        {"04_fact_order": {"order_id", "order_status", "refund_no"}},
                        {("04_fact_order", "order_status"): {"a", "b"}})
        self.assertFalse(r["ok"], r)
        self.assertEqual(len(r["stale_enums"]), 1, r)

    # ---------- 不误报 ----------
    def test_internal_columns_not_reported(self):
        """e2s 固定追加的 _id/_imported_at 不算缺列。"""
        r = self._check({"04_fact_order"},
                        {"04_fact_order": {"_id", "_imported_at", "order_id",
                                           "order_status", "refund_no"}},
                        {})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["missing_columns"], [])

    def test_code_columns_skipped_for_enum(self):
        """refund_no 是业务主键，catalog 只写样例，不能当枚举报错。"""
        r = self._check({"04_fact_order"},
                        {"04_fact_order": {"order_id", "order_status", "refund_no"}},
                        {("04_fact_order", "refund_no"):
                         {"REF999", "REF888", "REF777", "REF666"}})
        self.assertTrue(r["ok"], r)

    # ---------- 表级漂移 ----------
    def test_stale_and_missing_tables(self):
        r = self._check({"02_dim_customer"},
                        {"02_dim_customer": {"customer_id"}}, {})
        self.assertFalse(r["ok"], r)
        self.assertEqual(r["stale_tables"], ["04_fact_order"])
        self.assertEqual(r["missing_tables"], ["02_dim_customer"])

    def test_stale_column(self):
        r = self._check({"04_fact_order"},
                        {"04_fact_order": {"order_id"}}, {})
        self.assertFalse(r["ok"], r)
        cols = {x["column"] for x in r["stale_columns"]}
        self.assertIn("order_status", cols)

    # ---------- 连不上库 ----------
    def test_unreachable_db_is_skipped_not_failed(self):
        r = F.check_db("db1", self.tmp,
                       real_fn=lambda db: (None, None),
                       distinct_fn=lambda *a: None)
        self.assertTrue(r["skipped"])
        self.assertTrue(r["ok"], "不确定不等于漂移，不能误报失败")

    def test_no_catalog_is_reported(self):
        r = F.check_db("nonexistent_db", self.tmp,
                       real_fn=lambda db: (set(), {}),
                       distinct_fn=lambda *a: None)
        self.assertFalse(r["ok"])
        self.assertIn("catalog", r["skipped"])

    # ---------- 汇总输出 ----------
    def test_summary_contains_counts(self):
        results = [self._check({"04_fact_order"},
                               {"04_fact_order": {"order_id", "order_status",
                                                  "refund_no"}},
                               {("04_fact_order", "order_status"): {"x"}})]
        text = F.summary_text(results)
        self.assertIn("枚举", text)
        self.assertIn("合计", text)


class TruncationTest(unittest.TestCase):
    """元数据被截断时，必须"跳过"，绝不能当成"表/列被删了"。

    2026-11-23 实测事故：_real_tables 用 LIMIT 100 查 information_schema，
    而 db.execute 当时还硬顶 100 行，于是 150 列的库只看到 100 列 ——
    校验器报出「10_fact_order_status_log 表已不存在」「09_fact_review 6 列全丢」
    一整套假警报。真实情况是表和列都在，只是没查全。

    教训：不确定 ≠ 失败。取不全时必须闭嘴，不能喊狼来了——
    一个天天误报的检查器，最后会被所有人忽略，真出问题时也没人看。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="catalog_trunc_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        d = os.path.join(self.tmp, "db1")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "04_fact_order.md"), "w", encoding="utf-8") as f:
            f.write(MD % "04_fact_order")

    def test_real_tables_returns_none_when_truncated(self):
        """底层 execute 回报截断时，_real_tables 必须返回 (None, None)。"""
        from plugins.nl2s import db as dbmod
        real_execute = dbmod.execute

        def fake_execute(sql, db, max_rows=100, truncation=None):
            if truncation is not None:
                truncation["truncated"] = True
            return [{"t": "04_fact_order", "c": "order_id"}], ["t", "c"], None

        dbmod.execute = fake_execute
        try:
            tables, cols = F._real_tables("db1")
        finally:
            dbmod.execute = real_execute
        self.assertIsNone(tables, "取不全时必须报'不知道'，不能拿半份清单去比")
        self.assertIsNone(cols)

    def test_truncated_scan_is_skipped_not_flagged_as_drift(self):
        """截断 → 跳过该库，而不是报 stale/missing。"""
        orig = F._real_tables
        F._real_tables = lambda db: (None, None)
        try:
            r = F.check_db("db1", self.tmp)
        finally:
            F._real_tables = orig
        self.assertTrue(r["skipped"], r)
        self.assertTrue(r["ok"], "截断不是漂移，不能报失败")
        self.assertEqual(r["stale_tables"], [])
        self.assertEqual(r["stale_columns"], [])


class EnumHeuristicTest(unittest.TestCase):
    def test_looks_enum(self):
        for c in ("order_status", "refund_status", "pay_status", "member_level",
                  "channel", "is_deleted", "order_type"):
            self.assertTrue(F._looks_enum(c), c)

    def test_not_enum(self):
        for c in ("refund_no", "coupon_code", "product_id", "sku_code",
                  "order_number", "email"):
            self.assertFalse(F._looks_enum(c), c)


if __name__ == "__main__":
    unittest.main(verbosity=2)
