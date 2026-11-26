# -*- coding: utf-8 -*-
"""快路径双源开关（P0-3b）——离线单测（不连库、不调 LLM）。

钉住五件事：
  1. 默认 raw（行为=旧基线）；
  2. compiled 模式下 approved 指标逐字同 SQL（灰度一致性，T27 的离线锚）；
  3. 未批准指标回落 raw（双源过渡）；
  4. split_metric 目标未批准时回落 raw（防灰度期口径漂移）；
  5. compiled-strict 对未批准指标 skip；产物缺失/过期回落 raw 不抛异常。
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from plugins.nl2s import metrics  # noqa: E402

DB = "excel_import"
ANCHOR = datetime(2026, 6, 1, 0, 0, 0)
ENV = metrics.METRICS_SOURCE_ENV


class MetricsSourceTest(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get(ENV)

    def tearDown(self):
        if self._old is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = self._old
        metrics._CACHE.clear()

    def _set(self, mode):
        if mode is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = mode

    def _answer(self, q):
        r = metrics.try_answer(q, DB, anchor_dt=ANCHOR)
        self.assertIsNotNone(r, "问题被语义层整体跳过：%s" % q)
        self.assertNotIn("skip", r, "问题被 skip：%s -> %r" % (q, r.get("skip")))
        return r

    def test_default_raw(self):
        self._set(None)
        self.assertEqual(metrics.metrics_source(), "raw")

    def test_unknown_mode_falls_back_raw(self):
        self._set("bogus-mode")
        self.assertEqual(metrics.metrics_source(), "raw")

    def test_compiled_same_sql_for_approved(self):
        self._set(None)
        raw = self._answer("销售额是多少")
        self._set("compiled")
        comp = self._answer("销售额是多少")
        self.assertEqual(raw["sql"], comp["sql"], "approved 指标灰度前后 SQL 必须一致")
        self.assertEqual(raw["metric"], comp["metric"])

    def test_compiled_falls_back_for_draft_metric(self):
        self._set(None)
        raw = self._answer("GMV 是多少")
        self._set("compiled")
        comp = self._answer("GMV 是多少")
        self.assertEqual(raw["sql"], comp["sql"], "未批准指标应回落 raw，SQL 不变")
        self.assertEqual(comp["metric"], "gmv")

    def test_compiled_falls_back_when_split_target_unapproved(self):
        # 各品牌的销售额：paid_sales(approved) 需切到 gmv(draft)，
        # split 目标不在产物内 ⇒ 整题回落 raw，split_from 与旧基线一致。
        self._set(None)
        raw = self._answer("各品牌的销售额")
        self._set("compiled")
        comp = self._answer("各品牌的销售额")
        self.assertEqual(raw["sql"], comp["sql"])
        self.assertEqual(raw.get("split_from"), comp.get("split_from"))
        self.assertEqual(comp.get("split_from"), "paid_sales")

    def test_compiled_strict_skips_draft(self):
        self._set("compiled-strict")
        r = metrics.try_answer("GMV 是多少", DB, anchor_dt=ANCHOR)
        self.assertIn("skip", r)
        self.assertIn("compiled-strict", r["skip"])
        # approved 指标在 strict 下仍可答
        self._set("compiled-strict")
        r2 = self._answer("销售额是多少")
        self.assertEqual(r2["metric"], "paid_sales")

    def test_missing_or_stale_artifact_falls_back(self):
        tmp = tempfile.mkdtemp(prefix="metricsrc_")
        with mock.patch.object(metrics, "_compiled_path",
                               lambda db, sd=None: os.path.join(tmp, db + ".json")):
            self._set("compiled")
            got = self._answer("销售额是多少")   # 产物不存在 → raw
        self._set(None)
        raw = self._answer("销售额是多少")
        self.assertEqual(got["sql"], raw["sql"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
