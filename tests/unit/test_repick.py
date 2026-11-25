# -*- coding: utf-8 -*-
"""候选重调（repick）的安全不变式。

这些断言钉的不是"效果"，而是"不会闯祸"——因为 repick 会真的从候选里删表，
删错一张就是答不出来。每条都对应一次实测踩坑：

  1. 单字词元必须被排除（否则「额」「量」命中所有表，等于不剪）
  2. 维表零命中才剪；事实表一律不动（度量语义靠同义词，匹配不到 ≠ 不需要）
  3. 实体疑问句（什么/哪些/谁）保留维表（「买了些什么」要商品名称）
  4. 桥表保护（两个保留表之间的中间表不能删，否则模型自己编 JOIN）
  5. 主表永远排第一（顺序是给模型的强信号）
  6. 判不出就不剪（主表零命中 → 原样返回）
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(_HERE))
sys.path.insert(0, os.path.dirname(ROOT))

from plugins.nl2s import repick as RP                    # noqa: E402
from plugins.nl2s import selector as S                   # noqa: E402

CATALOG = os.path.join(ROOT, "data", "catalog")


def _md(rows, extra="## %s（20 行）\n"):
    """拼一个 catalog 风格的字段表。rows=[(列名, 类型, 说明)]"""
    out = [extra % "t", "| 字段 | 类型 | 说明 | 取值 |", "|---|---|---|---|"]
    for c, t, d in rows:
        out.append("| %s | %s | %s |  |" % (c, t, d))
    return "\n".join(out)


class TestTerms(unittest.TestCase):
    def test_single_cjk_chars_excluded(self):
        terms = RP.question_terms("多少额量价")
        self.assertTrue(all(len(t) >= 2 for t in terms if not t.isascii()))
        self.assertNotIn("额", terms)
        self.assertNotIn("量", terms)

    def test_bigram_and_ascii(self):
        terms = RP.question_terms("最近一个月有多少订单")
        self.assertIn("订单", terms)
        self.assertIn("最近", terms)
        self.assertIn("sku_code", RP.question_terms("查 SKU_CODE"))

    def test_stopword_not_matched(self):
        t = {"name": "01_dim_x", "zh_desc": "", "keywords": [], "_md": _md(
            [("x_id", "INT", "主键 ID")])}
        n, hits = RP.table_need(t, RP.question_terms("说明一下"))
        self.assertEqual(n, 0, "「说明」是列说明里的噪声词，不该算命中")


class TestRepickRules(unittest.TestCase):
    def _index(self):
        tables = [
            {"name": "01_dim_category", "zh_desc": "商品分类", "keywords": [],
             "_md": _md([("category_id", "INT", "分类 ID"),
                         ("category_name", "VARCHAR", "分类名称")])},
            {"name": "02_dim_customer", "zh_desc": "客户", "keywords": [],
             "_md": _md([("customer_id", "INT", "客户 ID"),
                         ("customer_name", "VARCHAR", "客户名称")])},
            {"name": "03_dim_product", "zh_desc": "商品/产品", "keywords": [],
             "_md": _md([("product_id", "INT", "商品 ID"),
                         ("product_name", "VARCHAR", "商品名称")])},
            {"name": "04_fact_order", "zh_desc": "订单", "keywords": [],
             "_md": _md([("order_id", "INT", "订单 ID"),
                         ("order_no", "VARCHAR", "订单编号"),
                         ("order_time", "DATETIME", "下单时间")])},
            {"name": "05_fact_order_item", "zh_desc": "订单明细", "keywords": [],
             "_md": _md([("order_id", "INT", "订单 ID"),
                         ("quantity", "INT", "数量"),
                         ("line_amount", "DECIMAL", "行小计金额")])},
        ]
        return {"db": "t", "tables": tables}

    REL = {"05_fact_order_item": [("04_fact_order", "order_id")],
           "03_dim_product": [("01_dim_category", "category_id")]}

    def _detail(self, tables, primary):
        return {"tables": list(tables), "primary": primary, "scores": {},
                "fk_added": ["02_dim_customer"], "fact_recalled": [],
                "supplement_added": []}

    def test_dim_pruned_fact_kept(self):
        """维表零命中被剪，事实表即使零命中也不动。"""
        idx = self._index()
        d = self._detail(["04_fact_order", "02_dim_customer", "03_dim_product"],
                         "04_fact_order")
        out = RP.repick("一共有多少订单", d, idx, {}, mode="dimall",
                        abstain_no_hit=False)
        self.assertEqual(out["tables"][0], "04_fact_order")
        self.assertNotIn("02_dim_customer", out["tables"])
        self.assertNotIn("03_dim_product", out["tables"], "问题没提商品，商品维表该剪")

    def test_entity_question_keeps_dims(self):
        """实体疑问句保留维表：问「买了些什么」需要商品名称。

        两个口径对比，证明保护是**有条件触发**的：
          dimall（实体保护）→ 03 留下
          dim   （无保护）  → 03 被剪（问题里没有"商品"字样）
        """
        idx = self._index()
        d = self._detail(["05_fact_order_item", "03_dim_product", "10_fact_log"],
                         "05_fact_order_item")
        kept = RP.repick("订单 3002 里都买了些什么？", d, idx, {}, mode="dimall",
                         abstain_no_hit=False)
        self.assertIn("03_dim_product", kept["tables"])
        pruned = RP.repick("订单 3002 里都买了些什么？", d, idx, {}, mode="dim",
                           abstain_no_hit=False)
        self.assertNotIn("03_dim_product", pruned["tables"])

    def test_non_entity_prunes_more(self):
        """同样候选，去掉疑问词就该剪得更狠——证明保护是有条件的。"""
        idx = self._index()
        d = self._detail(["05_fact_order_item", "03_dim_product", "02_dim_customer"],
                         "05_fact_order_item")
        out = RP.repick("订单 3002 的明细金额", d, idx, {}, mode="dimall",
                        abstain_no_hit=False)
        self.assertNotIn("03_dim_product", out["tables"])

    def test_primary_demoted_when_pruned(self):
        """主表被剪掉后不能仍挂在第一位——那等于给模型一个错的强信号。"""
        idx = self._index()
        d = self._detail(["01_dim_category", "04_fact_order"], "01_dim_category")
        out = RP.repick("一共有多少订单", d, idx, {}, mode="dimall",
                        abstain_no_hit=False)
        self.assertNotIn("01_dim_category", out["tables"])
        self.assertEqual(out["tables"][0], "04_fact_order")
        self.assertEqual(out["repick"]["primary_moved_from"], "01_dim_category")

    def test_broken_link_pruned(self):
        """与锚点无 JOIN 路径且零命中的表必须剪——否则模型只能编联表条件。"""
        idx = self._index()
        idx["tables"].append({"name": "99_fact_orphan", "zh_desc": "孤儿日志",
                              "keywords": [], "_md": _md([("x", "INT", "编号")])})
        rel = {"05_fact_order_item": [("04_fact_order", "order_id")]}
        d = self._detail(["04_fact_order", "99_fact_orphan"], "04_fact_order")
        out = RP.repick("一共有多少订单", d, idx, rel, mode="dimall",
                        abstain_no_hit=False)
        self.assertNotIn("99_fact_orphan", out["tables"])

    def test_bridge_protected(self):
        """A—B—C 链上删掉 B 会断链，B 必须留下（哪怕自己零命中）。"""
        idx = self._index()
        rel = {"04_fact_order": [("02_dim_customer", "customer_id")],
               "05_fact_order_item": [("04_fact_order", "order_id")]}
        # 05 与 02 都保留（05 靠"数量"，02 靠"客户"），04 是中间桥
        d = self._detail(["05_fact_order_item", "04_fact_order", "02_dim_customer"],
                         "05_fact_order_item")
        out = RP.repick("每个客户买了多少件", d, idx, rel, mode="dimall",
                        abstain_no_hit=False)
        self.assertIn("05_fact_order_item", out["tables"])
        self.assertIn("02_dim_customer", out["tables"])
        # 04 自身命中「订单」以外的零命中时靠桥保护留下（这里命中"订单"也算）
        self.assertIn("04_fact_order", out["tables"])

    def test_primary_first(self):
        idx = self._index()
        d = self._detail(["02_dim_customer", "04_fact_order"], "04_fact_order")
        out = RP.repick("各城市订单数", d, idx, {}, mode="dimall",
                        abstain_no_hit=False)
        self.assertEqual(out["tables"][0], "04_fact_order")

    def test_abstain_when_primary_unknown(self):
        """整张候选表都零命中（「工单量是多少」——库里没有工单）→ 原样返回。"""
        idx = self._index()
        d = self._detail(["04_fact_order", "02_dim_customer"], "04_fact_order")
        out = RP.repick("工单量是多少", d, idx, {}, mode="dimall",
                        abstain_no_hit=False)
        self.assertEqual(out["repick"]["abstain"], "no-term-hit")
        self.assertEqual(out["tables"], ["04_fact_order", "02_dim_customer"])

    def test_too_few_fallback(self):
        """剪到只剩一张"自己也说不清为何需要"的表 → 回退原候选。"""
        idx = self._index()
        d = self._detail(["01_dim_category", "02_dim_customer"], "01_dim_category")
        out = RP.repick("一共有多少订单", d, idx, {}, mode="dimall",
                        abstain_no_hit=False)
        self.assertEqual(out["repick"]["abstain"], "no-term-hit")
        self.assertEqual(len(out["tables"]), 2)

    def test_single_fact_answer_allowed(self):
        """「多少订单」只需要订单表一张——单表答案必须被允许，不能当异常回退。"""
        idx = self._index()
        d = self._detail(["04_fact_order", "02_dim_customer", "03_dim_product"],
                         "04_fact_order")
        out = RP.repick("一共有多少订单", d, idx, {}, mode="dimall",
                        abstain_no_hit=False)
        self.assertEqual(out["tables"], ["04_fact_order"])

    def test_structural_keeps_bm25_topk(self):
        """structural 口径只剪结构性补表；BM25 选进来的表一律不动。"""
        idx = self._index()
        base = self._detail(["04_fact_order", "02_dim_customer"], "04_fact_order")
        out = RP.repick("一共有多少订单", dict(base, fk_added=["02_dim_customer"]),
                        idx, {}, mode="structural", abstain_no_hit=False)
        self.assertNotIn("02_dim_customer", out["tables"], "外键补进来的应剪掉")
        out2 = RP.repick("一共有多少订单", dict(base, fk_added=[]),
                         idx, {}, mode="structural", abstain_no_hit=False)
        self.assertIn("02_dim_customer", out2["tables"], "BM25 选的即使零命中也不剪")


class TestRealCatalog(unittest.TestCase):
    """真实 catalog 冒烟：目标题必须剪掉 3 张维表且订单表仍在第一。"""

    def test_target_question(self):
        index = S.load_index(CATALOG, "excel_import")
        if not index:
            self.skipTest("catalog 不存在")
        rel = S.load_relations(CATALOG, "excel_import")
        glo = S.load_glossary(CATALOG, "excel_import")
        q = "最近一个月一共有多少订单"
        d = S.select_tables_detail(q, index, glossary=glo, relations=rel,
                                   k=5, max_tables=6)
        out = RP.repick(q, d, index, rel, max_tables=6, mode="dimall",
                        abstain_no_hit=False)
        self.assertEqual(out["tables"][0], "04_fact_order")
        for t in ("02_dim_customer", "03_dim_product", "01_dim_category"):
            self.assertNotIn(t, out["tables"], "%s 与「多少订单」无关，应剪掉" % t)
        self.assertLess(len(out["tables"]), len(d["tables"]))

    def test_entity_question_keeps_product_dim(self):
        index = S.load_index(CATALOG, "excel_import")
        if not index:
            self.skipTest("catalog 不存在")
        rel = S.load_relations(CATALOG, "excel_import")
        glo = S.load_glossary(CATALOG, "excel_import")
        q = "订单 3002 里都买了些什么？"
        d = S.select_tables_detail(q, index, glossary=glo, relations=rel,
                                   k=5, max_tables=6)
        out = RP.repick(q, d, index, rel, max_tables=6, mode="dimall",
                        abstain_no_hit=False)
        self.assertIn("03_dim_product", out["tables"], "「买了些什么」需要商品名称")


if __name__ == "__main__":
    unittest.main(verbosity=2)
