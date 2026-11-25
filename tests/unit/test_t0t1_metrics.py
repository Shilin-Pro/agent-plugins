# -*- coding: utf-8 -*-
"""T0/T1 基线离线校验（不连库、不调 LLM）。

锁三件事（2026-11-25）：
  1. 基线 JSON 存在且 schema 完整（historical / measured / definitions 三节）；
  2. 分位数结构合法（n/p50/p90/p99，无负值）；
  3. 定义与实现一致：t1 缺失必须有原因字段（失败轮不许静默无值）。
"""
import json
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

BASELINE = os.path.join(_ROOT, "results", "runs",
                        "t0t1-baseline-20261125.json")


class T0T1BaselineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(BASELINE, "r", encoding="utf-8") as f:
            cls.j = json.load(f)

    def test_schema_sections(self):
        for k in ("schema_version", "date", "definitions",
                  "historical", "measured"):
            self.assertIn(k, self.j, "缺字段 %s" % k)
        self.assertIn("t0", self.j["definitions"])
        self.assertIn("t1", self.j["definitions"])

    def test_historical_numbers(self):
        h = self.j["historical"]
        self.assertTrue(h.get("available"), "历史回算不可用")
        self.assertGreater(h.get("rows", 0), 0, "没有历史轮次")
        for key in ("elapsed_ms_all", "elapsed_ms_ok"):
            st = h[key]
            self.assertGreater(st.get("n", 0), 0, "%s 无样本" % key)
            for q in ("p50", "p90", "p99"):
                self.assertIsInstance(st.get(q), (int, float))
                self.assertGreaterEqual(st[q], 0)
        # 没有分段计时这件事必须写明，不许假装有 T1
        self.assertIn("没有分段计时", h.get("note", ""))

    def test_measured_real_run(self):
        m = self.j["measured"]
        self.assertTrue(m.get("available"), "没有实测数据")
        self.assertGreater(m.get("questions", 0), 0)
        cov = m.get("coverage") or {}
        self.assertGreater(cov.get("t0", 0), 0, "T0 一个样本都没有")
        for row in (m.get("rows") or []):
            if row.get("ok") and row.get("t1_ms") is None:
                self.assertTrue(row.get("t1_reason"),
                                "T1 缺失必须给原因：%r" % (row,))


if __name__ == "__main__":
    unittest.main(verbosity=2)
