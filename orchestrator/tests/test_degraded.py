# -*- coding: utf-8 -*-
"""降级模式：模型不可用时也不能"答不了就干等 60 秒"。

盯四件事：
  1. 规则未命中 -> 明确告知降级，且**一次 LLM 都没调**；
  2. 规则命中   -> 照常执行插件、用模板渲染，仍然零 LLM；
  3. 插件失败   -> 用规则总结错误，不走 LLM 失败处置（那条会再调一次模型）；
  4. 开关有效   -> 非降级时规则未命中仍会调 LLM（否则等于把功能永久关掉）。

dispatch 与 route.decide 用桩替换：本文件测的是"降级分支会不会偷偷调模型"，
插件执行本身由 test_dispatch 覆盖，不在这里重复。
"""
import unittest
from unittest import mock

from . import helpers

main = __import__("main")
router = __import__("router")


def _ok_env():
    return {"ok": True,
            "data": {"rows": [{"city": "深圳", "n": 3}], "columns": ["city", "n"],
                     "row_count": 1, "sql": "SELECT 1"},
            "meta": {}}


def _fake_decision():
    d = router.Decision()
    d.action = "call"
    d.plugin = "fakesql"
    d.params = {"db": "demo", "question": "每个维度的数量"}
    d.hop = "rule"
    d.reason = "测试桩"
    return d


class TestDegraded(unittest.TestCase):
    def setUp(self):
        self.stub = helpers.StubLLM()
        self._orig_llm = router.llm
        router.llm = self.stub
        self.addCleanup(lambda: setattr(router, "llm", self._orig_llm))

    def test_rule_miss_returns_degraded_without_llm(self):
        with mock.patch.object(main.route, "decide", return_value=None):
            r = main.handle("随便问一句", plugins_root=helpers.FAKES_ROOT,
                            degraded=True)
        self.assertTrue(r.get("degraded"))
        self.assertIn("降级", r["answer"])
        self.assertEqual(r["llm_hops"], 0)
        self.assertEqual(self.stub.calls, [], "降级模式不允许调用模型")

    def test_rule_hit_dispatches_without_llm(self):
        with mock.patch.object(main.route, "decide", return_value=_fake_decision()), \
                mock.patch.object(main.dispatch, "run",
                                  return_value=(_ok_env(), {"exit_code": 0,
                                                            "source": "stub"})):
            r = main.handle("每个维度的数量", plugins_root=helpers.FAKES_ROOT,
                            degraded=True)
        self.assertEqual(self.stub.calls, [], "降级模式不允许调用模型")
        self.assertEqual(r["llm_hops"], 0)
        self.assertTrue(r.get("direct_render"))
        self.assertTrue(r["answer"].strip(), "应该至少有模板渲染的结果")

    def test_plugin_failure_uses_rule_summary(self):
        bad = {"ok": False, "data": {},
               "error": {"code": "BOOM", "message": "炸了", "hint": "重试"}}
        with mock.patch.object(main.route, "decide", return_value=_fake_decision()), \
                mock.patch.object(main.dispatch, "run",
                                  return_value=(bad, {"exit_code": 1,
                                                      "source": "stub"})):
            r = main.handle("每个维度的数量", plugins_root=helpers.FAKES_ROOT,
                            degraded=True)
        self.assertEqual(self.stub.calls, [], "失败处置也不允许调模型")
        self.assertEqual(r["llm_hops"], 0)
        self.assertTrue(r["answer"].strip())

    def test_normal_mode_still_calls_llm(self):
        """反证：非降级时规则未命中仍然走模型，说明开关没有把正常链路关死。"""
        self.stub.chat_replies = [{"content": "我不太确定"}]
        with mock.patch.object(main.route, "decide", return_value=None):
            r = main.handle("随便问一句", plugins_root=helpers.FAKES_ROOT,
                            degraded=False)
        self.assertEqual(len(self.stub.calls), 1, "正常模式应当调一次 hop1")
        self.assertFalse(r.get("degraded"))

    def test_rule_hit_direct_render_counts_zero_hops(self):
        """规则命中 + 直接渲染：一次模型都没调，不能记成 1。"""
        with mock.patch.object(main.route, "decide", return_value=_fake_decision()), \
                mock.patch.object(main.dispatch, "run",
                                  return_value=(_ok_env(), {"exit_code": 0,
                                                            "source": "stub"})), \
                mock.patch.object(main.render, "should_answer_directly",
                                  return_value=(True, "测试桩")):
            r = main.handle("每个维度的数量", plugins_root=helpers.FAKES_ROOT)
        self.assertEqual(self.stub.calls, [], "规则命中不应调用模型")
        self.assertEqual(r["llm_hops"], 0)
        self.assertEqual(r["trace"].llm_hops(), 0)

    def test_rule_hit_summary_counts_one_hop(self):
        """规则命中 + LLM 总结：真实只调 1 次，不能记成 2。"""
        self.stub.text_replies = ["这是总结"]
        with mock.patch.object(main.route, "decide", return_value=_fake_decision()), \
                mock.patch.object(main.dispatch, "run",
                                  return_value=(_ok_env(), {"exit_code": 0,
                                                            "source": "stub"})), \
                mock.patch.object(main.render, "should_answer_directly",
                                  return_value=(False, "测试桩")), \
                mock.patch.object(main.render, "wants_analysis",
                                  return_value=False):
            r = main.handle("每个维度的数量", plugins_root=helpers.FAKES_ROOT)
        self.assertEqual(len(self.stub.calls), 1, "只应调用一次总结模型")
        self.assertEqual(r["llm_hops"], 1)
        self.assertEqual(r["trace"].llm_hops(), 1)

    def test_degraded_still_tries_rules_with_history(self):
        """有上文时正常模式禁用规则；降级模式必须仍然试——否则多轮一定答不了。"""
        with mock.patch.object(main.route, "decide", return_value=None) as m:
            main.handle("那广州呢", plugins_root=helpers.FAKES_ROOT,
                        history=[{"role": "user", "content": "各城市订单数"}],
                        degraded=True)
        self.assertTrue(m.called, "降级模式下有 history 也要尝试规则路由")
        self.assertEqual(self.stub.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
