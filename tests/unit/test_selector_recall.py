# -*- coding: utf-8 -*-
"""选表：实体强召回 + 主表语义判定（离线）。

为什么这三件事值得钉死
----------------------
1. **实体强召回**：问「各个品牌分别卖出去多少钱」时，金额所在表
   `04_fact_order` BM25 只有 0.76 分（排第 8），k=3/5/6 都截不到
   → prompt 里没有金额字段 → 模型用 quantity*unit_price 硬凑，数值错但不报错。
2. **强召回不能改对为错**：无脑给事实表加分，会把 BM25 本来正确的
   「库存小于100的商品」（应选商品表）改成明细表。
3. **主表判定不能覆盖 BM25 的正确答案**：我第一版无条件用判定结果覆盖，
   把「销售额最高的前5个商品」「退款金额最多的订单」「哪个分类的商品卖得最好」
   三题改坏（Top1 从 14/14 掉到 11/14）。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s import selector as S  # noqa: E402

CAT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "data", "catalog")
DB = "excel_import"


def _sel(q, k=6, max_tables=6):
    idx = S.load_index(CAT, DB)
    if not idx:
        return None
    return S.select_tables_detail(
        q, idx, glossary=S.load_glossary(CAT, DB),
        relations=S.load_relations(CAT, DB), k=k, max_tables=max_tables)


class FactRecallTest(unittest.TestCase):
    """实体强召回：只补候选，绝不改 BM25 排序。"""

    def test_metric_words_detected(self):
        for q in ("各个品牌分别卖出去多少钱", "销售额是多少", "统计退款金额"):
            self.assertTrue(any(w in q for w in S._METRIC_WORDS), q)

    def test_refund_question_maps_refund_table_only(self):
        """退款题只能补退款表；发货表哪怕分数低也不能被"加分"顶上来。"""
        names = ["04_fact_order", "05_fact_order_item",
                 "07_fact_shipment", "08_fact_refund"]
        got = S._fact_targets("退款金额最多的订单", names)
        self.assertEqual(got[0], "08_fact_refund", got)
        self.assertNotIn("07_fact_shipment", got)

    def test_payment_question_maps_payment_table(self):
        names = ["04_fact_order", "06_fact_payment", "08_fact_refund"]
        got = S._fact_targets("使用支付宝支付的订单有多少", names)
        self.assertEqual(got[0], "06_fact_payment", got)

    def test_calc_pulls_both_order_and_item(self):
        names = ["03_dim_product", "04_fact_order", "05_fact_order_item"]
        got = S._fact_targets("各个品牌分别卖出去多少钱", names)
        self.assertIn("04_fact_order", got, "金额在订单表，必须召回")
        self.assertIn("05_fact_order_item", got)

    def test_product_attr_no_fact_recall(self):
        names = ["03_dim_product", "04_fact_order", "05_fact_order_item"]
        got = S._fact_targets("库存小于100的商品", names)
        self.assertEqual(got, [], "商品属性题不该被塞事实表")


class PrimaryHintTest(unittest.TestCase):
    """主表判定：只在"算数题却选了维表"时覆盖。"""

    def test_glossary_wins(self):
        hint = S._primary_hint("平均客单价是多少",
                               ["04_fact_order", "05_fact_order_item",
                                "02_dim_customer"],
                               glossary_hits=[{"tables": ["04_fact_order"]}])
        self.assertEqual(hint, "04_fact_order",
                         "术语表指明用哪张表，优先级最高")

    def test_product_attr_prefers_product_dim(self):
        hint = S._primary_hint("库存小于100的商品",
                               ["03_dim_product", "01_dim_category",
                                "05_fact_order_item"])
        self.assertEqual(hint, "03_dim_product",
                         "商品属性题主体是商品表，不是分类表")

    def test_calc_prefers_item_fact(self):
        hint = S._primary_hint("各个品牌卖出去多少钱",
                               ["03_dim_product", "05_fact_order_item",
                                "04_fact_order"])
        self.assertEqual(hint, "05_fact_order_item")

    def test_no_override_when_bm_already_fact(self):
        """BM25 已是事实表 → 不覆盖（回归：曾把退款题的退款表改成明细表）。"""
        self.assertFalse(S._primary_is_reasonable(
            "退款金额最多的订单", "08_fact_refund", "05_fact_order_item"))

    def test_override_when_bm_is_dim_but_needs_fact(self):
        """BM25 是维表、但题要算数 → 应该覆盖。"""
        self.assertTrue(S._primary_is_reasonable(
            "各个品牌卖出去多少钱", "03_dim_product", "05_fact_order_item"))

    def test_no_override_when_hint_is_dim(self):
        """hint 也是维表时不动（避免「哪个分类的商品卖得最好」被改判）。"""
        self.assertFalse(S._primary_is_reasonable(
            "哪个分类的商品卖得最好", "01_dim_category", "03_dim_product"))


class EndToEndSelectionTest(unittest.TestCase):
    """真实 catalog 上的行为：既要有强召回，也不能破坏原有正确结果。"""

    @classmethod
    def setUpClass(cls):
        if not S.load_index(CAT, DB):
            raise unittest.SkipTest("没有 catalog，跳过")

    def test_buried_fact_table_is_recalled(self):
        """核心修复：金额表必须进候选（回归 0.76 分排第 8 的 bug）。"""
        d = _sel("各个品牌分别卖出去多少钱，按品牌分组")
        self.assertIn("04_fact_order", d["tables"],
                      "算数题必须召回订单表（金额所在表）")
        self.assertIn("05_fact_order_item", d["tables"])

    def test_product_attr_not_dragged_to_fact(self):
        d = _sel("库存小于100的商品")
        self.assertEqual(d["tables"][0], "03_dim_product",
                         "库存题主体应是商品表")

    def test_primary_stable_for_known_good_cases(self):
        """这些题 BM25 本来是对的，改动不能把它们弄坏。"""
        cases = {
            "销售额最高的前5个商品": "05_fact_order_item",
            "退款金额最多的订单": "08_fact_refund",
            "使用支付宝支付的订单有多少": "06_fact_payment",
            "订单状态变更记录里操作人是谁": "10_fact_order_status_log",
        }
        for q, want in cases.items():
            d = _sel(q)
            self.assertEqual(d.get("primary"), want, q)

    def test_refund_question_does_not_pull_shipment(self):
        """回归：旧版加分把 07_fact_shipment 顶到第一，退款题生成发货 SQL。"""
        d = _sel("退款金额最多的订单")
        self.assertEqual(d["primary"], "08_fact_refund")
        self.assertEqual(d["tables"][0], "08_fact_refund",
                         "主表必须是退款表，不能是 BM25 里顺带出现的发货表")

    def test_detail_tables_unaffected(self):
        """纯查询不因为加分逻辑多塞无关表（保持精简）。"""
        d = _sel("会员等级是金卡的客户名单")
        self.assertLessEqual(len(d["tables"]), 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
