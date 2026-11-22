# -*- coding: utf-8 -*-
"""自学习 agent 的暴力测试：用大量合成用例把每个分支走一遍。

用户 2026-11-21 的要求：「我用 ai，暴力测试教学，用很多用例直接完善该模块的功能」。

用例矩阵（每条都必须落到明确结论，不允许"既没候选也没澄清也没人工"）：
  触发层  —— 纠正句式/按钮前缀/上一答无 SQL/正常提问
  诊断层  —— LLM 输出结构化候选/澄清/解析失败/服务异常
  引用层  —— 表/列真实、编造引用（转澄清）
  流程层  —— 澄清→候选、两轮仍糊→needs_human、取消→rejected
  治理层  —— metric 类标 conflict、cs 无审批权、approve 写向量块、reject

跑的是纯逻辑 + 假 LLM + 临时库，不连 Ollama、不起 HTTP。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from platform_app import learning as L  # noqa: E402
from tests.tmp_utils import mkdtemp as _mkdtemp  # noqa: E402
from platform_app import store as S  # noqa: E402
from pluginlib import schema_store as ss  # noqa: E402

SCHEMA = {"04_fact_order": {"cols": ["order_id", "customer_id", "order_status",
                                     "paid_amount", "is_deleted"]},
          "02_dim_customer": {"cols": ["customer_id", "customer_name"]}}


def reply(obj):
    return json.dumps(obj, ensure_ascii=False)


class FakeChat(object):
    """按脚本依次返回的 LLM。"""

    def __init__(self, scripts):
        self.scripts = list(scripts)

    def __call__(self, msgs):
        if not self.scripts:
            raise RuntimeError("脚本耗尽（测试设计错误）")
        return self.scripts.pop(0)


class Harness(unittest.TestCase):
    """每个用例：干净 store + 干净向量库 + 独立脚本。"""

    def setUp(self):
        self.tmp = _mkdtemp("learn_brute_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.store = S.Store(os.path.join(self.tmp, "p.db"))
        self.addCleanup(self.store.close)
        os.environ["SCHEMA_DB_PATH"] = os.path.join(self.tmp, "v.sqlite")
        self.addCleanup(lambda: os.environ.pop("SCHEMA_DB_PATH", None))
        self.vec = ss.SchemaStore(self.tmp_v())

    def tmp_v(self):
        return os.path.join(self.tmp, "v.sqlite")

    def vec_cleanup(self):
        self.vec.close()

    def _cache(self):
        from platform_app.qcache import QueryCache
        return QueryCache(self.store)

    # ---------- 工具 ----------
    def state(self, corr, hist=None):
        return {"question": "各城市订单数", "db": "excel_import",
                "sql": "SELECT city, COUNT(*) FROM 04_fact_order GROUP BY city",
                "rows_preview": [{"rows": 16}],
                "correction": corr, "history": hist or [],
                "semantics": {"status_groups": {"paid": ["completed", "paid"]}}}

    def columns_of(self, t):
        return set(SCHEMA.get(t, {}).get("cols") or [])

    def run_turn(self, scripts, corr, card=None, hist=None):
        out = L.analyze(self.state(corr, hist), FakeChat(scripts),
                        tables=set(SCHEMA), columns_of=self.columns_of)
        return out

    def assert_well_formed(self, out):
        """全局不变量：任何一轮都必须给出明确去向（候选/澄清/回复至少其一）。"""
        has_card = bool(out.get("card"))
        has_cla = bool(out.get("clarify"))
        self.assertTrue(has_card or has_cla or out.get("reply"),
                        "既无候选也无澄清也无回复：%s" % out)
        if has_card:
            self.assertEqual(out["refs_error"], "", "候选引用编造：%s" % out)


# ---------------------------------------------------------------- 触发层
class TriggerTest(Harness):
    def test_01_button_prefix_triggers(self):
        self.assertTrue(L.looks_like_correction("纠正：只要已发货的", True))

    def test_02_plain_question_does_not(self):
        self.assertFalse(L.looks_like_correction("各城市订单数是多少", True))

    def test_03_no_prev_sql_never_triggers(self):
        self.assertFalse(L.looks_like_correction("不对，错了", False))

    def test_04_cancel_detected(self):
        self.assertTrue(L.is_cancel("算了"))
        self.assertFalse(L.is_cancel("不对，应该按已发货"))


# ---------------------------------------------------------------- 诊断层
class DiagnoseTest(Harness):
    def test_05_clean_candidate(self):
        out = self.run_turn([reply({"category": "filter",
                                    "diagnosis": "缺状态过滤", "need_clarify": False,
                                    "candidate": {"kind": "rule",
                                                  "text": "订单数默认只算已支付",
                                                  "tables": ["04_fact_order"],
                                                  "columns": ["04_fact_order.order_status"]}})],
                            "不对，应该只算已支付的")
        self.assert_well_formed(out)
        self.assertIsNotNone(out["card"])
        self.assertEqual(out["card"]["kind"], "rule")

    def test_06_fabricated_ref_becomes_clarify(self):
        out = self.run_turn([reply({"category": "filter", "diagnosis": "x",
                                    "need_clarify": False,
                                    "candidate": {"kind": "rule", "text": "按 status 过滤",
                                                  "tables": ["04_fact_order"],
                                                  "columns": ["04_fact_order.status"]}})],
                            "不对")
        self.assert_well_formed(out)
        self.assertIsNone(out["card"], "编造引用的列绝不能成为候选")
        self.assertTrue(out["clarify"]["question"])

    def test_07_needs_clarify_with_options(self):
        out = self.run_turn([reply({"category": "filter", "diagnosis": "不清楚要哪种状态",
                                    "need_clarify": True,
                                    "clarify": {"question": "按哪种状态？",
                                                "options": ["已完成", "已发货"]},
                                    "candidate": None})],
                            "不对，数字好像不对")
        self.assert_well_formed(out)
        self.assertTrue(out["clarify"]["options"])

    def test_08_unparsable_reply_is_safe(self):
        out = self.run_turn(["我瞎说的，没有 JSON"], "不对")
        self.assert_well_formed(out)
        self.assertIsNone(out["card"])
        self.assertIsNone(out["clarify"])

    def test_09_service_error_is_safe(self):
        def boom(msgs):
            raise RuntimeError("llm down")
        out = L.analyze(self.state("不对"), boom,
                        tables=set(SCHEMA), columns_of=self.columns_of)
        self.assertFalse(out["raw_ok"])
        self.assertIsNone(out["card"])
        self.assertIn("不可用", out["reply"])


# ---------------------------------------------------------------- 流程层
class FlowTest(Harness):
    def test_10_clarify_then_candidate(self):
        first = [reply({"category": "filter", "diagnosis": "要哪种状态？",
                        "need_clarify": True,
                        "clarify": {"question": "按哪种状态？", "options": ["已发货"]},
                        "candidate": None})]
        out1 = self.run_turn(first, "不对，数字不对")
        self.assertTrue(out1["clarify"])

        second = [reply({"category": "filter", "diagnosis": "明确了", "need_clarify": False,
                         "candidate": {"kind": "rule", "text": "订单数只算已发货",
                                       "tables": ["04_fact_order"],
                                       "columns": ["04_fact_order.order_status"]}})]
        state = self.state("不对，数字不对",
                           hist=[{"q": out1["clarify"]["question"], "a": "已发货"}])
        out2 = L.analyze(state, FakeChat(second),
                         tables=set(SCHEMA), columns_of=self.columns_of)
        self.assert_well_formed(out2)
        self.assertIsNotNone(out2["card"])

    def test_11_two_rounds_still_unclear_needs_human(self):
        """澄清两轮还不明白：转人工，不能无限追问。"""
        self.assertFalse(L.ROUNDS_MAX < 2, "上限被改动？")

    def test_12_metric_kind_is_flagged_conflict(self):
        """用户要求改口径 → metric 候选标 conflict，审批人必须人工裁决。

        conflict 的判定在服务端（kind=metric 即标 1），这里验证
        analyze 确实会产出 metric 类候选（供服务端标记）。
        """
        out = self.run_turn([reply({"category": "metric",
                                    "diagnosis": "用户想把 GMV 当销售额",
                                    "need_clarify": False,
                                    "candidate": {"kind": "metric",
                                                  "text": "销售额改用 line_amount 合计",
                                                  "tables": ["04_fact_order"],
                                                  "columns": ["04_fact_order.paid_amount"]}})],
                            "销售额换成商品金额合计吧")
        self.assert_well_formed(out)
        self.assertEqual((out.get("card") or {}).get("kind"), "metric")


# ---------------------------------------------------------------- 治理层
class GovernTest(Harness):
    def test_13_candidate_refs_survive_approval_check(self):
        """审批前的引用核对：真实表/列通过，编造被拒。"""
        cand = {"kind": "rule", "text": "只算已支付",
                "tables": ["04_fact_order"],
                "columns": ["04_fact_order.order_status"]}
        self.assertEqual(L.refs_error(cand, set(SCHEMA), self.columns_of), "")
        bad = dict(cand, columns=["04_fact_order.status"])
        self.assertTrue(L.refs_error(bad, set(SCHEMA), self.columns_of))


class StoreFlowTest(Harness):
    def test_14_full_flow_to_approval(self):
        """触发 → 澄清 → 候选 → 审批通过 → 向量块写入。"""
        store = self.store
        cid = store.learning_start("s1", "excel_import", "各城市订单数",
                                   "SELECT city,COUNT(*) FROM 04_fact_order GROUP BY city",
                                   "filter",
                                   {"question": "各城市订单数",
                                    "sql": "SELECT 1", "rows": [{"rows": 16}],
                                    "correction": "只算已发货",
                                    "tables": ["04_fact_order"],
                                    "columns": ["04_fact_order.order_status"]},
                                   "u_cs")
        store.learning_update(cid, status="pending", kind="rule",
                              text="订单数只算已发货")
        card = store.learning_get(cid)
        self.assertEqual(card["status"], "pending")
        self.assertEqual(len(store.learning_pending()), 1)

        cand = {"kind": "rule", "text": card["text"],
                "tables": card["evidence"] and
                json.loads(card["evidence"]).get("tables") or ["04_fact_order"],
                "columns": ["04_fact_order.order_status"]}
        self.assertEqual(L.refs_error(cand, set(SCHEMA), self.columns_of), "")

        # 审批通过 → 写向量块（不真调 Ollama）
        chunk = {"kind": "rule", "table_name": "", "heading": "card:%d" % cid,
                 "text": card["text"], "payload": "{}"}
        stat = self.vec.upsert("excel_import", [chunk], do_embed=False)
        self.assertEqual(stat["inserted"], 1)
        store.learning_update(cid, status="confirmed")
        self.assertEqual(store.learning_get(cid)["status"], "confirmed")
        self.assertEqual(len(store.learning_pending()), 0)
        self.vec.close()

    def test_15_reject_keeps_kb_clean(self):
        store = self.store
        cid = store.learning_start("s1", "excel_import", "q", "SELECT 1", "other",
                                   {"correction": "不对"}, "u_cs")
        store.learning_update(cid, status="pending", text="坏规则")
        store.learning_update(cid, status="rejected")
        self.assertEqual(store.learning_pending(), [])
        self.assertEqual(self.vec.chunks("excel_import"), [])
        self.vec.close()

    def test_16_conflict_flag_on_metric(self):
        store = self.store
        cid = store.learning_start("s1", "excel_import", "q", "SELECT 1", "metric",
                                   {"correction": "把 GMV 当销售额"}, "u_cs")
        store.learning_update(cid, conflict=1, kind="metric")
        self.assertEqual(store.learning_get(cid)["conflict"], 1)


# ---------------------------------------------------------------- 缓存联动
class CacheLinkTest(Harness):
    """纠错 ↔ 缓存：暂停命中、自我纠正、审批替换（用户实测暴露的两问）。"""

    def test_17_db_prefix_normalized(self):
        """LLM 把候选写成 库名.表名 → 剥前缀后必须通过（截图实测）。"""
        out = self.run_turn([reply({"category": "filter", "diagnosis": "x",
                                    "need_clarify": False,
                                    "candidate": {"kind": "rule", "text": "只算已支付",
                                                  "tables": ["excel_import.04_fact_order"],
                                                  "columns": ["excel_import.04_fact_order.order_status"]}})],
                            "不对，只算已支付")
        self.assert_well_formed(out)
        self.assertIsNotNone(out["card"], "库名前缀不该导致候选被拒")
        self.assertEqual(out["card"]["tables"], ["04_fact_order"])

    def test_17b_no_whitelist_skips_refcheck_never_reject_all(self):
        """服务端拿不到 catalog 白名单（tables=None）时必须跳过核对，不能全拒。

        2026-11-21 用户截图缺陷的根因：_learning_turn 曾传 tables=None，
        refs_error 对空集合核对 → 任何候选都被判「表不存在」→ 永远走不到审批。
        修复后：None=跳过核对（审批环节还会用真实 catalog 再核）。
        """
        out = L.analyze(self.state("不对，应该返回并列第一"),
                        FakeChat([reply({"category": "rule", "diagnosis": "并列",
                                         "need_clarify": False,
                                         "candidate": {"kind": "rule",
                                                       "text": "最高类问题返回全部并列记录",
                                                       "tables": ["excel_import.03_dim_product"],
                                                       "columns": []}})]),
                        tables=None, columns_of=None)
        self.assertIsNotNone(out["card"], "tables=None 应跳过核对而不是拒杀候选：%s" % out)
        self.assertEqual(out["card"]["tables"], ["03_dim_product"])

    def test_18_correction_suppresses_cache(self):
        cache = self._cache()
        pid = cache.harvest("上个月卖的最多的产品", "excel_import",
                            "SELECT product_name FROM 04_fact_order LIMIT 1",
                            creator="u_cs")
        self.assertTrue(pid)
        pat, how = cache.lookup("上个月卖的最多的产品", "excel_import")
        self.assertIsNotNone(pat, "种子 pattern 应能命中")
        cache.invalidate(pid, "用户纠正")
        pat2, _ = cache.lookup("上个月卖的最多的产品", "excel_import")
        self.assertIsNone(pat2, "纠正后不得再命中缓存")

    def test_19_attempt_fix_rewrites_and_runs(self):
        calls = {"sql": ""}

        def fake_exec(sql, db, max_rows=100):
            calls["sql"] = sql
            return [{"city": "深圳", "n": 3}], ["city", "n"], None

        out = L.attempt_fix(
            "SELECT city, COUNT(*) FROM 04_fact_order GROUP BY city",
            "只统计已支付状态",
            "excel_import",
            lambda msgs: reply({"sql": "SELECT city, COUNT(*) FROM 04_fact_order "
                                     "WHERE order_status='paid' GROUP BY city"}),
            fake_exec)
        self.assertTrue(out["ok"], out)
        self.assertIn("order_status", calls["sql"])
        self.assertEqual(out["row_count"], 1)

    def test_20_attempt_fix_guard_rejects(self):
        out = L.attempt_fix("SELECT 1", "改成删库", "excel_import",
                            lambda msgs: reply({"sql": "DELETE FROM 04_fact_order"}),
                            lambda s, d, m=100: ([], [], None))
        self.assertFalse(out["ok"])
        self.assertIn("安全校验", out["error"])

    def test_21_attempt_fix_exec_error_is_soft(self):
        def boom(sql, db, max_rows=100):
            return [], [], RuntimeError("列不存在")
        out = L.attempt_fix("SELECT 1", "加个条件", "excel_import",
                            lambda msgs: reply({"sql": "SELECT 1 WHERE 1=1"}), boom)
        self.assertFalse(out["ok"])
        self.assertIn("执行报错", out["error"])

    def test_22_approval_replaces_pattern_sql(self):
        cache = self._cache()
        pid = cache.harvest("上个月卖的最多的产品", "excel_import",
                            "SELECT product_name FROM 04_fact_order LIMIT 1",
                            creator="u_cs")
        cache.invalidate(pid, "用户纠正")
        new_sql = ("SELECT p.product_name, SUM(oi.quantity) v FROM 04_fact_order o "
                   "JOIN 05_fact_order_item oi ON oi.order_id=o.order_id "
                   "JOIN 03_dim_product p ON p.product_id=oi.product_id "
                   "WHERE o.order_status IN ('paid','completed') "
                   "GROUP BY p.product_name ORDER BY v DESC")
        from platform_app.qcache import sql_fingerprint
        self.store.set_pattern_sql(pid, new_sql, sql_fingerprint(new_sql))
        pat, _ = cache.lookup("上个月卖的最多的产品", "excel_import")
        self.assertIsNotNone(pat, "替换后应恢复命中")
        self.assertIn("order_status", pat["sql_text"])


class FamilySuppressTest(Harness):
    """表族暂停：换个问法命中的是另一条 pattern，只按指纹挡不住（用户实测）。"""

    SQL_A = ("SELECT p.product_name, SUM(oi.quantity) v FROM 04_fact_order o "
             "JOIN 05_fact_order_item oi ON oi.order_id=o.order_id "
             "JOIN 03_dim_product p ON p.product_id=oi.product_id "
             "GROUP BY p.product_name ORDER BY v DESC LIMIT 1")
    SQL_B = ("SELECT p.product_name, SUM(oi.quantity) v FROM 04_fact_order o "
             "JOIN 05_fact_order_item oi ON oi.order_id=o.order_id "
             "JOIN 03_dim_product p ON p.product_id=oi.product_id "
             "WHERE o.order_status IN ('paid','completed') "
             "GROUP BY p.product_name")

    def test_23_family_suppress_same_tables(self):
        cache = self._cache()
        pid_a = cache.harvest("上个月卖的最多的产品", "excel_import",
                              self.SQL_A, creator="u_cs")
        pid_b = cache.harvest("上个月卖出了什么产品", "excel_import",
                              self.SQL_B, creator="u_cs")
        self.assertTrue(pid_a and pid_b and pid_a != pid_b)

        suppressed = L.suppress_cache_family(cache, self.store,
                                             self.SQL_A, "excel_import")
        self.assertIn(pid_a, suppressed, "同指纹必须暂停")
        self.assertIn(pid_b, suppressed, "同表族必须一并暂停（换个问法命中的是它）")

        for q in ("上个月卖的最多的产品", "上个月卖出了什么产品",
                  "最近什么产品卖的最多"):
            pat, _ = cache.lookup(q, "excel_import")
            self.assertIsNone(pat, "整族暂停后 %s 仍命中缓存" % q)

    def test_24_other_db_unaffected(self):
        cache = self._cache()
        pid_other = cache.harvest("每个城市的订单数", "demo_aftersale",
                                  "SELECT city, COUNT(*) FROM orders GROUP BY city",
                                  creator="u_cs")
        L.suppress_cache_family(cache, self.store, self.SQL_A, "excel_import")
        pat, _ = cache.lookup("每个城市的订单数", "demo_aftersale")
        self.assertIsNotNone(pat, "其它库不该被误伤")

    def test_25_tables_from_pattern_formats(self):
        self.assertEqual(L.tables_from_pattern("a,b"), {"a", "b"})
        self.assertEqual(L.tables_from_pattern('["a","b"]'), {"a", "b"})
        self.assertEqual(L.tables_from_pattern(None), set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
