# -*- coding: utf-8 -*-
"""在线测试（需要真实云端 LLM）：决策是否选对插件；失败信封能否驱动模型改参。

默认跳过，显式开启：
    $env:ORCH_LIVE_TESTS="1"; python -m unittest orchestrator.tests.test_llm_live -v
"""
import os
import unittest

from . import helpers

router = __import__("router")
registry = __import__("registry")
llm_mod = __import__("llm")


def _ms():
    return registry.manifests(helpers.FAKES_ROOT)


@unittest.skipUnless(os.environ.get("ORCH_LIVE_TESTS") == "1",
                     "在线测试：设 ORCH_LIVE_TESTS=1 才跑（要真实 LLM）")
class TestRealDecision(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            llm_mod.config()
        except Exception as e:  # noqa: BLE001
            raise unittest.SkipTest("未配置 LLM：%s" % e)
        # 每个用例都从"未探测"开始，保证走原生 function calling
        router._NATIVE_TOOLS["supported"] = None

    def test_picks_fakesql_for_aggregation(self):
        ms = _ms()
        d = router.decide("帮我看看 demo 库里每个维度的数量", ms)
        self.assertEqual(d.action, "call", d.to_dict())
        self.assertEqual(d.plugin, "fakesql")
        self.assertEqual(d.params.get("db"), "demo")
        self.assertTrue(d.params.get("question"))

    def test_picks_nothing_for_chitchat(self):
        ms = _ms()
        d = router.decide("你好，你能做什么？", ms)
        self.assertEqual(d.action, "answer", d.to_dict())
        self.assertTrue(d.answer)

    def test_failure_envelope_drives_retry(self):
        """ok:false 的 error.code + hint 原样回传后，模型应选择改参数重试。"""
        env = {"ok": False,
               "error": {"code": "TABLE_NOT_FOUND",
                         "message": "库 'nope' 不可用",
                         "hint": "把 db 改成 demo 后重试，这是唯一可用的库"},
               "meta": {"plugin": "fakedb", "elapsed_ms": 1}}
        f = router.handle_failure("查一下 nope 库的数据", "fakedb",
                                  {"db": "nope", "question": "查一下"}, env)
        self.assertEqual(f["action"], "retry", f)
        self.assertEqual(f["params"].get("db"), "demo")

    def test_summarize_uses_only_data(self):
        env = {"ok": True, "meta": {"elapsed_ms": 9, "plugin": "fakesql"},
               "data": {"rows": [{"dim": "alpha", "cnt": 12}, {"dim": "beta", "cnt": 7},
                                 {"dim": "gamma", "cnt": 3}],
                        "db": "demo"}}
        text, info = router.summarize("demo 库里每个维度有多少", "fakesql", env)
        self.assertIn("alpha", text)
        self.assertIn("12", text)
        self.assertGreater(info["llm_ms"], 0)


if __name__ == "__main__":
    unittest.main()