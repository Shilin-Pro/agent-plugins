# -*- coding: utf-8 -*-
"""pass^k 评测器自测（不连库、不调 LLM）。

为什么评测器也要测
------------------
评测器写错会**静默放过**产品缺陷（比如把"有对有错"判成通过）。
这里用假 run_fn/golden_fn 精确控制"每试几次对"，钉死三件事：
  1. pass^1 与 pass^k 的差异（抖动用例）
  2. oneof 允许并列正确答案（否则排名题会假失败）
  3. 黄金 SQL 失败时该题算未通过、但不崩
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s.tests import eval_golden as G  # noqa: E402


class CompareTest(unittest.TestCase):
    def test_scalar_equal_and_diff(self):
        self.assertTrue(G.compare([{"v": 16}], [{"x": 16}], "scalar")[0])
        self.assertFalse(G.compare([{"v": 16}], [{"x": 17}], "scalar")[0])

    def test_scalar_float_tolerance(self):
        self.assertTrue(G.compare([{"v": 1107.90}], [{"v": 1107.9000001}],
                                  "scalar")[0])
        self.assertFalse(G.compare([{"v": 1107.9}], [{"v": 1108.0}],
                                   "scalar")[0])

    def test_scalar_string(self):
        self.assertTrue(G.compare([{"v": "每日坚果混合装500g"}],
                                  [{"product_name": "每日坚果混合装500g"}],
                                  "scalar")[0])

    def test_rows_order_insensitive(self):
        a = [{"city": "上海", "n": 1}, {"city": "北京", "n": 2}]
        b = [{"city": "北京", "n": 2}, {"city": "上海", "n": 1}]
        self.assertTrue(G.compare(a, b, "rows")[0])

    def test_rows_detects_missing(self):
        a = [{"city": "上海"}, {"city": "北京"}]
        b = [{"city": "上海"}]
        self.assertFalse(G.compare(a, b, "rows")[0])

    def test_set_ignores_duplicates(self):
        a = [{"v": 1}, {"v": 1}, {"v": 2}]
        b = [{"v": 2}, {"v": 1}]
        self.assertTrue(G.compare(a, b, "set")[0])

    def test_oneof_allows_any_tie(self):
        """排名题常并列第一，命中任一即为对。"""
        expect = [{"v": "每日坚果混合装500g"}, {"v": "一级压榨花生油5L"}]
        self.assertTrue(G.compare(expect, [{"v": "一级压榨花生油5L"}],
                                  "oneof")[0])
        self.assertFalse(G.compare(expect, [{"v": "别的产品"}], "oneof")[0])


class EvaluateTest(unittest.TestCase):
    def _case(self, q="q", mode="scalar"):
        return {"id": "c1", "db": "d", "question": q,
                "golden_sql": "SELECT 1", "compare": mode}

    def test_pass_k_stricter_than_pass_1(self):
        """第 1 次对、后两次错 → pass^1 通过但 pass^3 不通过。"""
        seq = [True, False, False]

        def run_fn(case):
            ok = seq.pop(0)
            return ([{"v": 1}] if ok else [{"v": 2}]), None

        rep = G.evaluate([self._case()], k=3,
                         golden_fn=lambda c: ([{"v": 1}], None),
                         run_fn=run_fn)
        self.assertEqual(rep["passed_at_1"], 1)
        self.assertEqual(rep["passed_at_k"], 0)
        self.assertEqual(rep["flaky"], 1, "抖动用例必须被标记")

    def test_all_correct_passes(self):
        rep = G.evaluate([self._case()], k=3,
                         golden_fn=lambda c: ([{"v": 1}], None),
                         run_fn=lambda c: ([{"v": 1}], None))
        self.assertEqual(rep["passed_at_k"], 1)
        self.assertEqual(rep["flaky"], 0)

    def test_run_error_counts_as_fail(self):
        rep = G.evaluate([self._case()], k=2,
                         golden_fn=lambda c: ([{"v": 1}], None),
                         run_fn=lambda c: (None, "SQL_FAILED: boom"))
        self.assertEqual(rep["passed_at_k"], 0)
        self.assertIn("SQL_FAILED", rep["cases"][0]["attempts"][0]["error"])

    def test_golden_failure_is_skipped_not_crash(self):
        rep = G.evaluate([self._case()], k=3,
                         golden_fn=lambda c: (None, "Unknown column"),
                         run_fn=lambda c: ([{"v": 1}], None))
        self.assertEqual(rep["golden_failed"], 1)
        self.assertEqual(rep["ran"], 0)
        self.assertFalse(rep["cases"][0]["passed_at_k"])

    def test_summary_mentions_both_rates(self):
        rep = G.evaluate([self._case()], k=1,
                         golden_fn=lambda c: ([{"v": 1}], None),
                         run_fn=lambda c: ([{"v": 1}], None))
        text = G.summary(rep)
        self.assertIn("pass^1", text)
        self.assertIn("pass^1", text)   # k=1 时两者同名
        self.assertIn("对外口径", text)


class LoadCasesTest(unittest.TestCase):
    def test_real_cases_load(self):
        cases, bad = G.load_cases("excel_import")
        self.assertEqual(bad, [], "用例文件不应有坏行")
        self.assertGreaterEqual(len(cases), 8)
        for c in cases:
            self.assertTrue(c["question"], c)
            self.assertTrue(c["golden_sql"], c)
            self.assertIn(c["compare"], ("scalar", "oneof", "rows", "set"))

    def test_case_ids_unique(self):
        cases, _ = G.load_cases("excel_import")
        ids = [c["id"] for c in cases]
        self.assertEqual(len(ids), len(set(ids)), "用例 id 必须唯一")


if __name__ == "__main__":
    unittest.main(verbosity=2)
