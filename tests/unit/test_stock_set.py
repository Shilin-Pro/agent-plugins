# -*- coding: utf-8 -*-
"""按名称改库存（product_stock_set）：绝对赋值 + 名称唯一性守卫。

用户需求（2026-11-23）：「将充电器库存改为100件」
原本做不到——模板只有 product_restock（按 product_id 增量），模型因此
编了个不存在的 stock_adjust。新增 product_stock_set 补上"按名字改绝对值"。

核心风险：商品名会重名（实测库里「团队验收商品」有 27 行同名）。
所以必须有硬守卫：匹配到多行就拒绝并回滚，绝不能一次改掉一整片。
这些用例全部离线（用假 engine），不碰真实库。
"""
import os
import re
import unittest

from plugins.dml import executor as ex
from plugins.dml.lint import lint_template


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def _tasks():
    import json
    p = os.path.join(ROOT, "plugins", "dml", "registries", "tasks.json")
    with open(p, encoding="utf-8") as f:
        return json.load(f).get("tasks") or {}


class StockSetTemplateTest(unittest.TestCase):
    def setUp(self):
        self.tasks = _tasks()
        self.spec = self.tasks.get("product_stock_set")

    def test_template_exists(self):
        self.assertIsNotNone(self.spec, "product_stock_set 模板必须存在")

    def test_lint_clean(self):
        errs, _warns = lint_template("product_stock_set", self.spec)
        self.assertEqual(errs, [], "模板必须通过 lint：%s" % errs)

    def test_is_absolute_assignment_not_increment(self):
        """必须是 stock_qty = :stock_qty，不能是 stock_qty + :add_qty。

        用户说「改成 100」是绝对值；写成增量会变成 1200+100。
        """
        sql = self.spec["sql"]
        self.assertRegex(sql, r"SET\s+stock_qty\s*=\s*:stock_qty",
                         "必须是绝对赋值：%s" % sql)
        self.assertNotRegex(sql, r"stock_qty\s*\+\s*:",
                            "不能是增量表达式：%s" % sql)

    def test_located_by_name(self):
        self.assertRegex(self.spec["sql"], r"WHERE\s+product_name\s*=\s*:product_name")

    def test_requires_unique_row(self):
        """expect_affected 必须是 [1]：匹配多行就回滚。"""
        self.assertEqual(self.spec["guard"]["expect_affected"], [1],
                         "必须只接受恰好影响 1 行，否则重名商品会被批量改掉")

    def test_has_optimistic_lock(self):
        self.assertTrue(self.spec["guard"]["require_state_check"])
        where = re.split(r"\bWHERE\b", self.spec["sql"], flags=re.I)[-1]
        self.assertIn(":expect_status", where, "WHERE 必须带乐观锁")

    def test_stock_range_allows_zero(self):
        """min 必须是 0：把库存清零是合法需求。"""
        self.assertEqual(self.spec["params"]["stock_qty"]["min"], 0)

    def test_name_length_bounded(self):
        p = self.spec["params"]["product_name"]
        self.assertTrue(p.get("max_len"), "商品名必须限长，防止超长串进 SQL")
        self.assertGreaterEqual(p.get("min_len", 0), 2, "太短的名字容易匹配到一片")


class AliasRoutingTest(unittest.TestCase):
    """「库存改为」要归到新模板，但「补货」不能被抢走。"""

    def test_absolute_wording_maps_to_stock_set(self):
        from plugins.dml import alias
        known = set(_tasks())
        for t in ("库存改为", "库存改成", "库存设为", "设置库存"):
            name, err = alias.normalize_task(t, known)
            self.assertIsNone(err, t)
            self.assertEqual(name, "product_stock_set", t)

    def test_restock_still_resolves_or_stays_unmapped(self):
        """「补货」不能被归错到绝对赋值模板上。

        它可能解析成 product_restock，也可能解不出（交给 LLM 决定），
        但绝不能变成 product_stock_set——那是把"加 10 件"执行成"改成 10 件"。
        """
        from plugins.dml import alias
        known = set(_tasks())
        name, _err = alias.normalize_task("补货", known)
        self.assertNotEqual(name, "product_stock_set")


if __name__ == "__main__":
    unittest.main(verbosity=2)
