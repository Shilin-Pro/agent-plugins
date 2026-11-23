# -*- coding: utf-8 -*-
"""规则前置路由的回归用例（纯离线，不连库、不调模型）。

覆盖四类判断：
  1. 该路由的必须命中（查数 / 导入 / 写操作 / 能力询问）
  2. 不该路由的必须放行给 LLM（信息不全、闲聊、写操作缺前置状态）
  3. 角色裁剪后，没权限的插件不能被规则选中
  4. 多意图拆分只在该拆的时候拆

跑法：
    python -m orchestrator.tests.test_route_rules
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from orchestrator import registry, route  # noqa: E402


def _manifests(*names):
    ms, _bad = registry.load()
    if not names:
        return ms
    return {k: v for k, v in ms.items() if k in names}


class TestQueryRule(unittest.TestCase):
    def setUp(self):
        self.ms = _manifests()

    def test_group_by_question_routes_to_nl2s(self):
        d = route.decide("每个城市的订单数", self.ms, default_db="excel_import")
        self.assertIsNotNone(d)
        self.assertEqual(d.plugin, "nl2s")
        self.assertEqual(d.params["db"], "excel_import")
        self.assertEqual(d.params["question"], "每个城市的订单数")
        self.assertEqual(d.hop, "rule")

    def test_count_question_routes(self):
        d = route.decide("一共有多少个客户", self.ms, default_db="excel_import")
        self.assertEqual(d.plugin, "nl2s")

    def test_rank_question_routes(self):
        d = route.decide("销售额最高的前5个商品", self.ms, default_db="excel_import")
        self.assertEqual(d.plugin, "nl2s")

    def test_explicit_db_wins_over_default(self):
        d = route.decide("查一下 sales 库每个城市的订单数", self.ms,
                         default_db="excel_import")
        self.assertEqual(d.params["db"], "sales")

    def test_question_text_is_not_rewritten(self):
        q = "每个城市的订单数"
        d = route.decide(q, self.ms, default_db="excel_import")
        self.assertIn(q, d.params["question"])

    def test_no_db_no_route(self):
        """没有默认库、句子里也没有库名 -> 不猜，交给 LLM 追问。"""
        self.assertIsNone(route.decide("每个城市的订单数", self.ms, default_db=None))

    def test_smalltalk_does_not_route(self):
        self.assertIsNone(route.decide("你好", self.ms, default_db="excel_import"))
        self.assertIsNone(route.decide("今天天气不错", self.ms, default_db="excel_import"))

    def test_entity_without_aggregation_does_not_route(self):
        """只有实体、没有取数意图 -> 可能是闲聊或写操作，不抢 LLM 的活。"""
        self.assertIsNone(route.decide("订单表长什么样", self.ms,
                                       default_db="excel_import"))


class TestCapability(unittest.TestCase):
    def test_capability_answers_without_plugin(self):
        d = route.decide("你能做什么", _manifests(), default_db="excel_import")
        self.assertIsNotNone(d)
        self.assertEqual(d.action, "answer")
        self.assertEqual(d.hop, "rule")
        self.assertIn("查数", d.answer)

    def test_capability_requires_nl2s(self):
        """连查数权限都没有的角色，不该收到"我能查数"的回答。"""
        self.assertIsNone(route.decide("你能做什么", _manifests("dml"),
                                       default_db="excel_import"))


class TestWriteRule(unittest.TestCase):
    def setUp(self):
        self.ms = _manifests()

    def test_remark_is_fully_determined(self):
        d = route.decide("给订单3001加备注：周末送货", self.ms, default_db="excel_import")
        self.assertEqual(d.plugin, "dml")
        self.assertEqual(d.params["task"], "order_remark_append")
        self.assertEqual(d.params["params"]["order_id"], 3001)
        self.assertEqual(d.params["params"]["remark"], "周末送货")

    def test_ship_without_current_status_does_not_route(self):
        """缺 expect_status 时规则不能猜，否则只会 AFFECTED_MISMATCH。"""
        self.assertIsNone(route.decide("把订单3001发货", self.ms,
                                       default_db="excel_import"))

    def test_ship_with_current_status_routes(self):
        d = route.decide("订单3001现在是已付款，帮我发货", self.ms,
                         default_db="excel_import")
        self.assertEqual(d.plugin, "dml")
        self.assertEqual(d.params["task"], "order_ship")
        self.assertEqual(d.params["params"]["expect_status"], "paid")
        self.assertEqual(d.params["params"]["to_status"], "shipped")

    def test_refund_with_current_status_routes(self):
        d = route.decide("退款单8001当前是已审核，退款完成", self.ms,
                         default_db="excel_import")
        self.assertEqual(d.params["task"], "refund_finish")
        self.assertEqual(d.params["params"]["expect_status"], "approved")

    def test_level_change_needs_both_sides(self):
        d = route.decide("客户1001现在是银卡，改成金卡", self.ms,
                         default_db="excel_import")
        self.assertEqual(d.params["task"], "customer_level_set")
        self.assertEqual(d.params["params"]["expect_level"], "银卡")
        self.assertEqual(d.params["params"]["to_level"], "金卡")
        self.assertIsNone(route.decide("把客户1001改成金卡", self.ms,
                                       default_db="excel_import"))

    def test_write_not_routed_without_dml_permission(self):
        """客服角色只能查数：同样的话不能被规则选成写操作。"""
        ms = _manifests("nl2s")
        self.assertIsNone(route.decide("给订单3001加备注：周末送货", ms,
                                       default_db="excel_import"))


class TestImportRule(unittest.TestCase):
    def setUp(self):
        self.ms = _manifests()

    def test_import_with_path_routes(self):
        d = route.decide("把 D:/data/orders.xlsx 导入 excel_import", self.ms,
                         default_db="excel_import")
        self.assertEqual(d.plugin, "e2s")
        self.assertEqual(d.params["path"], "D:/data/orders.xlsx")
        self.assertEqual(d.params["mode"], "import")

    def test_inspect_mode(self):
        d = route.decide("把 D:/data/orders.xlsx 导入，只看结构不写库", self.ms,
                         default_db="excel_import")
        self.assertEqual(d.params["mode"], "inspect")

    def test_import_without_path_does_not_route(self):
        self.assertIsNone(route.decide("帮我导入一个表格", self.ms,
                                       default_db="excel_import"))

    def test_query_with_import_word_does_not_route_to_nl2s(self):
        """「导入」是写意图，不能被当成取数路由走。"""
        d = route.decide("把 D:/a.csv 导入后有多少行", self.ms,
                         default_db="excel_import")
        self.assertIsNone(d)     # 导入规则缺 db 也不该退化成查数

    def test_asking_about_import_result_is_not_an_import(self):
        """问「导入后有多少行」是在问结果，不是让平台去导入。

        真执行的话是 DROP + 重建整张表，只为回答一句"有多少行"。
        """
        for q in ("把 D:/a.csv 导入后有多少行",
                  "D:/a.csv 导入成功了吗",
                  "刚才那个表格导进去后有几条数据"):
            d = route.decide(q, self.ms, default_db="excel_import")
            self.assertIsNone(d, "「%s」不该被路由成写操作：%r" % (q, d))

    def test_plain_import_still_routes(self):
        """反向断言：正常导入不能被上面的护栏一起挡掉。"""
        for q in ("把 D:/a.csv 导入 excel_import",
                  "导入 D:/data/orders.xlsx 到 excel_import 库",
                  "把 D:/a.csv 入库"):
            d = route.decide(q, self.ms, default_db="excel_import")
            self.assertIsNotNone(d, "正常导入不该被拦：%s" % q)
            self.assertEqual(d.plugin, "e2s", q)


class TestSplitIntents(unittest.TestCase):
    def test_two_actions_split(self):
        parts = route.split_intents("查一下每个城市的订单数，然后把订单3001标记发货")
        self.assertEqual(len(parts), 2)

    def test_single_action_with_then_does_not_split(self):
        self.assertEqual(route.split_intents("查一下然后告诉我"), [])

    def test_no_connector_does_not_split(self):
        self.assertEqual(route.split_intents("每个城市的订单数"), [])

    def test_both_segments_need_actions(self):
        self.assertEqual(route.split_intents("订单数据；你好"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
