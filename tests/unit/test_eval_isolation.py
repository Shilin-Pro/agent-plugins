# -*- coding: utf-8 -*-
"""评测隔离（V1.1 切片 B）——cache bypass / sql_source / 重复运行离线校验。

三件事钉住：
  1. 评测不触生产仲裁缓存：make_ctx 注入独立 arbiter_cache_dir，
     plugin.run 把它透传给 arbiter.arbitrate(cache_dir=...)；
  2. 逐题记录 sql_source（metric/llm/error；"cache" 取值保留给平台统计，
     评测直调插件层本就不经过平台 qcache）；
  3. 重复运行：--runs>1 时每轮独立存 JSON，汇总带均值/极差（源码级钉住）。
跑法：python -m tests.unit.test_eval_isolation（不连 MySQL、不调 LLM）
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from plugins.nl2s.tests import eval_nl2s_accuracy as acc_mod    # noqa: E402
from plugins.nl2s.tests import eval_complex as cx_mod           # noqa: E402


class SqlSourceTest(unittest.TestCase):
    """sql_source 取值域：metric / llm / error（cache 保留给平台层）。"""

    def test_metric(self):
        self.assertEqual(acc_mod.sql_source_from({"path": "metric"}, True),
                         "metric")

    def test_llm(self):
        self.assertEqual(acc_mod.sql_source_from({"path": None, "sql": "SELECT 1"},
                                                 True), "llm")
        self.assertEqual(acc_mod.sql_source_from({}, True), "llm")

    def test_error(self):
        self.assertEqual(acc_mod.sql_source_from({}, False), "error")

    def test_complex_attempt_source(self):
        env_ok_metric = {"ok": True, "data": {"path": "metric"}, "meta": {}}
        self.assertEqual(cx_mod.attempt_sql_source(env_ok_metric),
                         ("metric", False))
        env_ok_llm = {"ok": True, "data": {"sql": "SELECT 1"},
                      "meta": {"arbiter": {"cached": True}}}
        self.assertEqual(cx_mod.attempt_sql_source(env_ok_llm),
                         ("llm", True), "仲裁缓存命中要单独如实记录")
        env_fail = {"ok": False, "error": {"code": "TIMEOUT"}}
        self.assertEqual(cx_mod.attempt_sql_source(env_fail), ("error", False))


class CacheBypassCtxTest(unittest.TestCase):
    """make_ctx：bypass on 注入独立仲裁缓存目录；off 不注入。"""

    def test_bypass_on_creates_isolated_dir(self):
        import shutil
        ctx = acc_mod.make_ctx("on")
        d = ctx.get("arbiter_cache_dir") or ""
        try:
            self.assertTrue(d and os.path.isdir(d), "独立缓存目录必须存在")
            self.assertTrue(ctx.get("cache_bypass"))
            self.assertNotIn("data" + os.sep + "cache", d,
                             "不得指向生产缓存 data/cache/")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_bypass_off_keeps_production_default(self):
        ctx = acc_mod.make_ctx("off")
        self.assertNotIn("arbiter_cache_dir", ctx)
        self.assertNotIn("cache_bypass", ctx)


class PluginPassthroughTest(unittest.TestCase):
    """plugin.run → arbiter.arbitrate 的 cache_dir 透传（源码级钉住）。"""

    def test_arbitrate_receives_ctx_cache_dir(self):
        import inspect
        from plugins.nl2s import plugin
        src = inspect.getsource(plugin)
        self.assertIn("cache_dir=(ctx or {}).get(\"arbiter_cache_dir\")", src,
                      "plugin 必须把 ctx.arbiter_cache_dir 透传给仲裁缓存，"
                      "否则评测会读/写生产缓存")
        # arbitrate 本身支持 cache_dir（评测隔离参数，2026-11-24 就预留了）
        from plugins.nl2s import primary_arbiter
        sig = inspect.signature(primary_arbiter.arbitrate)
        self.assertIn("cache_dir", sig.parameters)


class RepeatRunTest(unittest.TestCase):
    """重复运行（V1.1 §3）：--runs>1 每轮独立落盘 + 汇总均值/极差。"""

    def test_eval_accuracy_has_runs_args(self):
        import inspect
        src = inspect.getsource(acc_mod)
        for needle in ('"--runs"', '"--cache-bypass"',
                       '"runs_mean_accuracy_pct"', '"runs_spread_pct"'):
            self.assertIn(needle, src, "eval_nl2s_accuracy 缺 %s" % needle)

    def test_eval_complex_report_flags(self):
        import inspect
        src = inspect.getsource(cx_mod)
        self.assertIn('"cache_bypass"', src,
                      "eval_complex 报告必须带 cache_bypass 标记")
        self.assertIn('"sql_source"', src,
                      "eval_complex 逐次记录必须带 sql_source")


if __name__ == "__main__":
    unittest.main(verbosity=2)
