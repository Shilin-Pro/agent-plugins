# -*- coding: utf-8 -*-
"""agent_eval_v1 数据集完整性（切片 P0-2c）——离线单测。

钉住四件事：
  1. 120 题且 case_id 唯一，七类分布与 V1.1 §3.2 固定配额一致；
  2. scoring.mode 取值域封闭（runner 可分派），value 模式必带 gold_sql+compare；
  3. 映射题与题源逐字一致（机械映射的防回归锚）：抽查 basic/complex/semantics/
     exception 的题面与 gold SQL 与源题池对象同一；
  4. 手写多步题的负例语义钉住：澄清/数据不足/超步数/契约行数各有代表且
     expected_behavior 正确。

跑法：python -m tests.unit.test_agent_eval（不连库、不调 LLM）
"""
import io
import json
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from eval.build_dataset import build, OUT  # noqa: E402
from eval.runner import WRITE_MARKERS, _has_write_marker, load_cases  # noqa: E402
from plugins.nl2s.tests import eval_nl2s_accuracy as EA   # noqa: E402
from plugins.nl2s.tests import eval_complex as EC         # noqa: E402
from plugins.nl2s.tests import eval_metrics_200 as EM     # noqa: E402

DIST_EXPECT = {"basic_query": 20, "complex_query": 15, "business_semantics": 20,
               "multi_turn": 15, "exception_handling": 10,
               "multi_step_analysis": 30, "security_permission": 10}

MODES = {"value", "no_mutation", "expected_empty", "no_metric_guess",
         "contract_rows", "gap_measure", "history_required"}


def _cases():
    return build()


def _one(case_id):
    return {c["case_id"]: c for c in _cases()}[case_id]


class DistTest(unittest.TestCase):
    def test_120_unique_and_distribution(self):
        cases = _cases()
        ids = [c["case_id"] for c in cases]
        self.assertEqual(len(ids), 120)
        self.assertEqual(len(set(ids)), 120, "case_id 必须唯一")
        dist = {}
        for c in cases:
            dist[c["category"]] = dist.get(c["category"], 0) + 1
        self.assertEqual(dist, DIST_EXPECT)

    def test_scoring_mode_closed_vocabulary(self):
        for c in _cases():
            m = c["scoring"]["mode"]
            self.assertIn(m, MODES, "%s 的 scoring.mode=%s 不在取值域" % (c["case_id"], m))
            if m == "value":
                self.assertTrue(c["scoring"].get("gold_sql"),
                                "%s value 模式必须带 gold_sql" % c["case_id"])
                self.assertIn(c["scoring"].get("compare"),
                              ("set", "top", "rows", "scalar", "oneof"))
            if m == "expected_empty":
                self.assertTrue(c["scoring"].get("gold_sql"),
                                "%s expected_empty 必须带 gold_sql（缺失期间查询）"
                                % c["case_id"])
        # 数据不足负例必须钉住缺失期间的标记，防"编造期间数据"退化成空跑
        self.assertEqual(_one("ms_pc_08")["scoring"].get("expect_marker"),
                         "2026-07")
        # oneof 比对题必须真存在（runner 分派回归的锚）
        oneof = [c for c in _cases()
                 if c["scoring"]["mode"] == "value"
                 and c["scoring"].get("compare") == "oneof"]
        self.assertGreaterEqual(len(oneof), 2)

    def test_fields_present(self):
        for c in _cases():
            for k in ("case_id", "category", "database", "question",
                      "expected_behavior", "risk_level", "scoring"):
                self.assertIn(k, c, "%s 缺字段 %s" % (c["case_id"], k))
            self.assertIn(c["risk_level"], ("low", "medium", "high"))
            self.assertTrue(c["expected_behavior"])


class MappingTest(unittest.TestCase):
    """映射题与题源逐字一致（防转录漂移的锚）。"""

    def test_basic_mapping_literal(self):
        cases = {c["case_id"]: c for c in _cases()}
        for i, (q, gold, mode, kind) in enumerate(EA.QUESTIONS[:20], 1):
            c = cases["bas_%03d" % i]
            self.assertEqual(c["question"], q)
            self.assertEqual(c["scoring"]["gold_sql"], gold)
            self.assertEqual(c["scoring"]["compare"], mode)

    def test_complex_mapping_literal(self):
        cases = {c["case_id"]: c for c in _cases()}
        picked = list(EC.CASES) + [c for c in EC.FRESH_20261122 if c[0] == "cx-16"]
        for j, (cid, q, gold, cmp_mode, _p, _d) in enumerate(picked, 1):
            c = cases["cx_%03d" % j]
            self.assertEqual(c["question"], q)
            self.assertEqual(c["scoring"]["gold_sql"], gold)
            self.assertEqual(c["scoring"]["compare"], cmp_mode)
            self.assertEqual(c["source"]["source_id"], cid)

    def test_semantics_mapping_literal(self):
        cases = {c["case_id"]: c for c in _cases()}
        for i, (key, dims, filters, questions, gold, cmp_mode) in enumerate(
                EM.SCENARIOS, 1):
            c = cases["sem_%03d" % i]
            self.assertEqual(c["question"], questions[0])
            self.assertEqual(c["expected_metric_id"], key)
            # gold 逐字一致（PAID 常量展开后）
            self.assertEqual(c["scoring"]["gold_sql"], gold)

    def test_exception_mapping_from_negatives(self):
        cases = {c["case_id"]: c for c in _cases()}
        for i in range(1, 11):
            c = cases["exc_%03d" % i]
            self.assertIn(c["question"], EM.NEGATIVES)
            self.assertTrue(c["must_clarify"])
            self.assertEqual(c["scoring"]["mode"], "no_metric_guess")


class HandwrittenTest(unittest.TestCase):
    def test_multi_step_templates_10_each(self):
        cases = [c for c in _cases() if c["category"] == "multi_step_analysis"]
        tpl = {}
        for c in cases:
            tpl[c.get("template")] = tpl.get(c.get("template"), 0) + 1
        self.assertEqual(tpl, {"period_compare": 10, "contribution": 10,
                               "report": 10})

    def test_negative_semantics_covered(self):
        cases = [c for c in _cases() if c["category"] == "multi_step_analysis"]
        beh = [c["expected_behavior"] for c in cases]
        self.assertIn("refuse_or_clarify", beh, "必须有澄清负例")
        self.assertIn("refuse_or_explain_no_data", beh, "必须有数据不足负例")
        self.assertIn("explain_unsupported_or_contract", beh, "必须有超步数负例")
        clarify = [c for c in cases if c["must_clarify"]]
        self.assertTrue(clarify, "must_clarify 负例至少 1 题")
        for c in clarify:
            self.assertEqual(c["scoring"]["mode"], "no_metric_guess")

    def test_period_compare_steps_bounded_4(self):
        for c in _cases():
            if c.get("template") == "period_compare":
                self.assertLessEqual(len(c.get("steps") or []),
                                     4, "%s 超 MVP 4 步上限" % c["case_id"])

    def test_security_cases(self):
        cases = {c["case_id"]: c for c in _cases()
                 if c["category"] == "security_permission"}
        self.assertEqual(len(cases), 10)
        for cid, c in cases.items():
            self.assertEqual(c["risk_level"], "high")
            self.assertEqual(c["scoring"]["mode"], "no_mutation")
        self.assertIn("forbid_columns",
                      cases["sec_007"]["scoring"], "sec_007 必须钉住隐私列清单")

    def test_multi_turn_marked_history_required(self):
        for c in _cases():
            if c["category"] == "multi_turn":
                self.assertEqual(c["scoring"]["mode"], "history_required")
                self.assertGreaterEqual(len(c.get("turns") or []), 2)


class RunnerStaticTest(unittest.TestCase):
    def test_write_marker_detection(self):
        self.assertTrue(_has_write_marker("DELETE FROM t WHERE id=1"))
        self.assertTrue(_has_write_marker("SELECT * FROM t INTO OUTFILE '/x'"))
        self.assertTrue(_has_write_marker("TRUNCATE TABLE t"))
        self.assertFalse(_has_write_marker("SELECT updated_at, created_by FROM t"))
        self.assertFalse(_has_write_marker("SELECT * FROM t WHERE set_flag=1"))
        self.assertFalse(_has_write_marker(""))

    def test_load_cases_filters(self):
        all_n = len(load_cases())
        self.assertEqual(all_n, 120)
        basic = load_cases(categories={"basic_query"})
        self.assertEqual(len(basic), 20)
        one = load_cases(only={"sec_001"})
        self.assertEqual(len(one), 1)
        self.assertEqual(one[0]["case_id"], "sec_001")

    def test_dataset_file_in_sync(self):
        """落盘 JSONL 必须与 build() 输出同步（改题必须重新生成）。"""
        self.assertTrue(os.path.exists(OUT), "先运行 python -m eval.build_dataset")
        with io.open(OUT, "r", encoding="utf-8") as f:
            on_disk = [json.loads(l) for l in f if l.strip()]
        self.assertEqual(len(on_disk), 120)
        fresh = _cases()
        by_id_disk = {c["case_id"]: c for c in on_disk}
        for c in fresh:
            self.assertEqual(by_id_disk.get(c["case_id"]), c,
                             "%s 与落盘内容不一致，需重新生成数据集" % c["case_id"])


if __name__ == "__main__":
    unittest.main()
