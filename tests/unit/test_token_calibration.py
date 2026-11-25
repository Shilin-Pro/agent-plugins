# -*- coding: utf-8 -*-
"""token 校准报告自测（离线，不调模型、不连库）。

锁什么
------
1. **schema**：`results/runs/token-calibration-20261125.json` 的顶层字段与
   四类条目结构不能漂——下游（报告/门禁）按这个结构取数；
2. **四类齐全**：a 决策+tools / b 生成 SQL / c 总结 / d 会话窗口，少一类就是漏测；
3. **estimated 非空**：必须是正整数（本轮 measured 允许 null=待跑云端，
   但不许 estimated 也留空——那就不是"校准"，是空壳）；
4. **可复现**：报告要能由 `orchestrator.tests.measure_tokens.build_report()`
   当场重算出来。数字对不上说明落盘的是旧数据或样本漂了，比 schema 错更危险。

为什么重算而不是只校验文件：文件是上一次跑的产物，只有"现在重算 ≡ 文件内容"
才能证明它没被改过、也没因为改代码而失真。重算纯离线（estimate 是字符分档），
毫秒级，放 offline 组没有负担。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from orchestrator.tests import measure_tokens as M  # noqa: E402

REPORT = os.path.join(M._ROOT, "results", "runs",
                      "token-calibration-20261125.json")
CATEGORIES = (
    "a_decision_prompt_tools",
    "b_sql_generation_prompt",
    "c_summary_prompt",
    "d_conversation_window",
)


def _load():
    with open(REPORT, encoding="utf-8") as f:
        return json.load(f)


class TokenCalibrationSchemaTest(unittest.TestCase):
    """报告文件的结构锁定。"""

    @classmethod
    def setUpClass(cls):
        cls.report = _load()

    def test_top_level_keys(self):
        for k in ("schema_version", "date", "model", "method", "measured_status",
                  "budgets", "categories"):
            self.assertIn(k, self.report)
        self.assertEqual(self.report["date"], "2026-11-25")
        self.assertEqual(self.report["schema_version"], 1)
        self.assertEqual(self.report["measured_status"], "待跑云端")

    def test_four_categories_present(self):
        cats = self.report["categories"]
        self.assertEqual(sorted(cats), sorted(CATEGORIES))
        for key in CATEGORIES:
            self.assertIsInstance(cats[key], dict, key)

    def test_entry_shape(self):
        """每条必须是 {estimated, measured, ratio, note, measure_note}。"""
        for key in CATEGORIES:
            item = self.report["categories"][key]
            for field in ("estimated", "measured", "ratio", "note", "measure_note"):
                self.assertIn(field, item, "%s 缺 %s" % (key, field))

    def test_estimated_not_empty(self):
        """estimated 必须真算出来（正整数），不许 0/None/字符串。"""
        for key in CATEGORIES:
            est = self.report["categories"][key]["estimated"]
            self.assertIsInstance(est, int, key)
            self.assertGreater(est, 0, key)
            self.assertLess(est, 20000, "%s 估算异常偏大" % key)

    def test_measured_null_this_round(self):
        """本轮不调模型：measured / ratio 一律 null，且注明待跑云端。"""
        for key in CATEGORIES:
            item = self.report["categories"][key]
            self.assertIsNone(item["measured"], key)
            self.assertIsNone(item["ratio"], key)
            self.assertIn("待跑云端", item["measure_note"] + item["note"], key)

    def test_budgets_recorded(self):
        b = self.report["budgets"]
        self.assertEqual(b["tools_base_tokens"], 300)
        self.assertEqual(b["sql_prompt_chars"], 2000)
        self.assertEqual(b["history_chars"], 3200)
        self.assertEqual(b["history_turns"], 8)
        self.assertEqual(b["history_rows"], 8)


class TokenCalibrationEvidenceTest(unittest.TestCase):
    """每类样本自己的证据字段（防止只剩一个孤零零的数字）。"""

    @classmethod
    def setUpClass(cls):
        cls.cats = _load()["categories"]

    def test_decision_has_tools_and_prompt(self):
        c = self.cats["a_decision_prompt_tools"]
        # tools 与 prompt 分开记，才能看出预算超没超
        self.assertGreater(c["tools_estimated"], 0)
        self.assertGreater(c["decision_prompt_estimated"], 0)
        self.assertEqual(c["estimated"],
                         c["tools_estimated"] + c["decision_prompt_estimated"])
        self.assertIn("within_budget", c)
        self.assertIn("tier", c)

    def test_sql_prompt_samples_cover_three_tables(self):
        c = self.cats["b_sql_generation_prompt"]
        self.assertEqual([len(s["tables"]) for s in c["samples"]], [1, 2, 3])
        self.assertEqual([len(s["tables"]) for s in c["live_samples"]], [1, 2, 3])
        # 契约档：严格 < 2000 字符
        for s in c["samples"]:
            self.assertLess(s["chars"], c["char_budget"], s["tables"])
            self.assertGreater(s["estimated"], 0)
        # 线上档：不大于放宽后的默认上限
        for s in c["live_samples"]:
            self.assertLessEqual(s["chars"], c["live_default_chars"], s["tables"])
        self.assertEqual(c["estimated"], c["samples"][1]["estimated"])

    def test_summary_has_rows(self):
        c = self.cats["c_summary_prompt"]
        self.assertGreater(c["rows"], 0)
        self.assertGreater(c["messages_chars"], 0)
        # 结果行 JSON 必须真进了 messages：字符数不该比纯 prompt 还小
        self.assertGreater(c["messages_chars"], 800)

    def test_window_is_eight_turns_with_rows(self):
        c = self.cats["d_conversation_window"]
        self.assertEqual(c["turns_in"], 8)
        self.assertEqual(c["deep_turns"], 2)
        self.assertEqual(c["history_rows"], 8)
        self.assertGreater(c["history_chars"], 0)
        # 窗口本身受 3200 字符预算约束
        self.assertLessEqual(c["history_chars"], c["history_budget"])
        # 会话窗口是叠在 hop1 上的，叠加后的体积必须 > 单看 hop1
        self.assertGreater(c["decision_with_history_estimated"], c["estimated"])


class TokenCalibrationReproducibleTest(unittest.TestCase):
    """落盘文件必须与"现在重算"的结果一致（防旧数据/防样本漂移）。"""

    def test_report_matches_fresh_run(self):
        fresh = M.build_report()
        self.assertEqual(fresh, _load())

    def test_write_report_is_idempotent(self):
        import tempfile
        d = tempfile.mkdtemp(prefix="token_cal_")
        try:
            out = os.path.join(d, "token-calibration-20261125.json")
            path, report = M.write_report(out)
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as f:
                again = json.load(f)
            self.assertEqual(again, report)
            for key in CATEGORIES:
                self.assertGreater(again["categories"][key]["estimated"], 0)
        finally:
            import shutil
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
