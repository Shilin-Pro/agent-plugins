# -*- coding: utf-8 -*-
"""router：tools 生成 / token 预算 / 决策解析（含降级）/ 总结输入瘦身。离线，不调 LLM。"""
import json
import unittest

from . import helpers

router = __import__("router")
tokens = __import__("tokens")
registry = __import__("registry")
llm_mod = __import__("llm")


def _fakes():
    return registry.manifests(helpers.FAKES_ROOT)


class TestBuildTools(unittest.TestCase):
    def test_openai_shape(self):
        tools, info = router.build_tools({"fakesql": _fakes()["fakesql"]})
        self.assertEqual(len(tools), 1)
        t = tools[0]
        self.assertEqual(t["type"], "function")
        fn = t["function"]
        self.assertEqual(fn["name"], "fakesql")
        self.assertIn("parameters", fn)
        self.assertEqual(fn["parameters"]["required"], ["db", "question"])
        self.assertEqual(fn["parameters"]["properties"]["db"]["type"], "string")
        self.assertEqual(fn["parameters"]["properties"]["max_rows"]["type"], "integer")
        self.assertLessEqual(len(fn["description"]), 240)
        # examples 不进 tool 定义
        self.assertNotIn("examples", fn)

    def test_two_plugin_budget_under_300(self):
        """契约硬约束：两个真实插件时 tools 总 token < 300（超了必须自动降级到不超）。"""
        ms = {k: v for k, v in _fakes().items() if k in ("fakesql", "fakedb")}
        tools, info = router.build_tools(ms)
        self.assertLess(info["est_tokens"], 300, info)
        self.assertTrue(info["within_budget"], info)
        self.assertLess(len(json.dumps(tools, ensure_ascii=False)), 1100)

    def test_tier_names(self):
        self.assertEqual(set(router.TIER_NAMES), {"full", "no_not", "short_when",
                                                  "params_only", "desc_only",
                                                  "name_only"})

    def test_degrades_when_over_budget(self):
        """5 个假插件塞 300 token 预算：必然降级，但每个插件都必须还在。"""
        ms = _fakes()
        tools, info = router.build_tools(ms, budget=300)
        # TIERS 是 ((档名, kwargs), ...)，档名要用 router.TIER_NAMES
        self.assertIn(info["tier"], router.TIER_NAMES)
        self.assertNotEqual(info["tier"], "full")
        self.assertEqual(sorted(t["function"]["name"] for t in tools), sorted(ms))

    def test_budget_is_a_hard_cap(self):
        ms = _fakes()
        for budget in (300, 400, 600, 1200):
            tools, info = router.build_tools(ms, budget=budget)
            self.assertLessEqual(info["est_tokens"], max(budget, 1) * 1.02,
                                 "预算 %s 被突破: %s" % (budget, info))

    def test_minimal_keeps_required(self):
        ms = _fakes()
        tools, info = router.build_tools(ms, budget=1)   # 逼到最狠档
        self.assertEqual(info["tier"], "name_only")
        by = {t["function"]["name"]: t for t in tools}
        self.assertEqual(by["fakesql"]["function"]["parameters"]["required"],
                         ["db", "question"])


class TestDecisionPrompt(unittest.TestCase):
    def test_prompt_has_no_schema_leak(self):
        ms = _fakes()
        msgs = router.decision_messages("看看数据", ms, [])
        text = json.dumps(msgs, ensure_ascii=False)
        for bad in ("excel_import", "dim_", "fact_", "SELECT", "t1_header_noise"):
            self.assertNotIn(bad, text)
        self.assertIn("看看数据", text)

    def test_prompt_mentions_each_plugin(self):
        ms = _fakes()
        text = json.dumps(router.decision_messages("x", ms, []), ensure_ascii=False)
        for n in ms:
            self.assertIn(n, text)


class TestDecisionParse(unittest.TestCase):
    def setUp(self):
        self.ms = _fakes()
        self.stub = helpers.StubLLM()
        self._orig = router.llm
        router.llm = self.stub
        self.addCleanup(lambda: setattr(router, "llm", self._orig))

    def test_native_tool_call(self):
        self.stub.chat_replies = [helpers.tool_call_message(
            "fakesql", {"db": "demo", "question": "每个维度的数量", "bogus": 1})]
        d = router.decide("每个维度的数量", self.ms)
        self.assertEqual(d.action, "call")
        self.assertEqual(d.plugin, "fakesql")
        self.assertEqual(d.params["db"], "demo")
        self.assertNotIn("bogus", d.params)
        self.assertTrue(any("bogus" in p for p in d.problems), d.problems)
        self.assertEqual(d.hop, "function_call")

    def test_native_no_tool_calls_means_answer(self):
        self.stub.chat_replies = [{"content": "我是调度器，能帮你查数和导表。"}]
        d = router.decide("你好，你能做什么", self.ms)
        self.assertEqual(d.action, "answer")
        self.assertEqual(d.answer, "我是调度器，能帮你查数和导表。")
        self.assertEqual(d.hop, "function_call")

    def test_integer_coercion(self):
        self.stub.chat_replies = [helpers.tool_call_message(
            "fakesql", {"db": "demo", "question": "q", "max_rows": "5"})]
        d = router.decide("q", self.ms)
        self.assertEqual(d.params["max_rows"], 5)
        self.assertIsInstance(d.params["max_rows"], int)

    def test_missing_required_reported(self):
        self.stub.chat_replies = [helpers.tool_call_message("fakesql", {"question": "q"})]
        d = router.decide("q", self.ms)
        self.assertEqual(d.action, "call")
        self.assertTrue(any("db" in p for p in d.problems), d.problems)

    def test_unknown_plugin(self):
        self.stub.chat_replies = [helpers.tool_call_message("nosuch", {"a": 1})]
        d = router.decide("q", self.ms)
        self.assertEqual(d.action, "answer")
        self.assertIn("nosuch", d.reason)

    def test_json_fallback_when_tools_unsupported(self):
        orig = router._NATIVE_TOOLS["supported"]
        router._NATIVE_TOOLS["supported"] = None
        self.addCleanup(lambda: router._NATIVE_TOOLS.__setitem__("supported", orig))

        self.stub.chat_raises = [llm_mod.LLMError("HTTP 400 tools not supported", status=400)]
        self.stub.chat_replies = [{"message": {"content": json.dumps(
            {"action": "call", "plugin": "fakedb",
             "params": {"db": "demo", "question": "q"}, "reason": "json 降级"})},
            "usage": {}, "elapsed_ms": 3}]
        d = router.decide("q", self.ms)
        self.assertEqual(d.hop, "json")
        self.assertEqual(d.action, "call")
        self.assertEqual(d.plugin, "fakedb")
        self.assertFalse(router._NATIVE_TOOLS["supported"])

    def test_json_fallback_answer(self):
        orig = router._NATIVE_TOOLS["supported"]
        router._NATIVE_TOOLS["supported"] = False
        self.addCleanup(lambda: router._NATIVE_TOOLS.__setitem__("supported", orig))
        self.stub.chat_replies = [{"message": {"content":
            '{"action":"answer","answer":"这个我不需要插件"}'},
            "usage": {}, "elapsed_ms": 2}]
        d = router.decide("概念问题", self.ms)
        self.assertEqual(d.action, "answer")
        self.assertEqual(d.answer, "这个我不需要插件")


class TestExtractJson(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(router._extract_json('{"a":1}'), {"a": 1})

    def test_fenced(self):
        raw = "```json\n{\"a\": 2}\n```"
        self.assertEqual(router._extract_json(raw), {"a": 2})

    def test_with_prose(self):
        s = '好的，决策如下：\n{"action":"answer","answer":"嘿 {嵌套} 也行"}\n完毕'
        self.assertEqual(router._extract_json(s)["answer"], "嘿 {嵌套} 也行")

    def test_broken(self):
        self.assertIsNone(router._extract_json("没有 JSON"))


class TestSummaryInput(unittest.TestCase):
    def test_summary_only_gets_data(self):
        env = {"ok": True,
               "data": {"rows": [{"a": 1}], "sql": "SELECT secret_col FROM secret_t"},
               "meta": {"elapsed_ms": 12, "plugin": "fakesql"}}
        msgs = router.summary_messages("q", "fakesql", env)
        user = [m for m in msgs if m["role"] == "user"][0]["content"]
        self.assertIn("fakesql", user)
        self.assertIn('"a": 1', user)
        self.assertNotIn("SELECT secret_col", user)

    def test_summary_strips_diagnostic_fields(self):
        # 2026-11-19：诊断字段喂给 hop2 会被原样复述进回答正文（用户截图实证）。
        # 修复：SUMMARY_STRIP_KEYS 扩名单，模型根本看不到这些字段的值。
        # 注：_shrink 会把被剥键名记进 _stripped_keys，键名出现在 prompt 属预期，
        # 所以这里断言"结构上没有诊断键 + 值不泄露"，不做字面 assertNotIn。
        env = {"ok": True,
               "data": {"rows": [{"城市": "深圳"}], "row_count": 1,
                        "table_used": ["04_fact_order"], "prompt_chars": 1916,
                        "gen_ms": 2823, "empty_repair": "confirmed_global",
                        "faq_terms": ["订单"]},
               "meta": {"elapsed_ms": 5538, "plugin": "nl2s"}}
        msgs = router.summary_messages("q", "nl2s", env)
        user = [m for m in msgs if m["role"] == "user"][0]["content"]
        self.assertIn("深圳", user)                       # 业务结果必须保留
        body = json.loads(user.split("插件结果（JSON）：\n", 1)[1])
        for bad in ("row_count", "table_used", "prompt_chars",
                    "gen_ms", "empty_repair", "faq_terms"):
            self.assertNotIn(bad, body["data"])           # 结构上已剥除
        for val in ("1916", "2823", "confirmed_global", "04_fact_order", "订单"):
            self.assertNotIn(val, user)                   # 值绝不泄露

    def test_rule_summary_strips_diagnostics(self):
        # 兜底正文同理：重试路径的 rule_summary 也不能把诊断字段倒给用户。
        env = {"ok": True,
               "data": {"rows": [{"a": 1}], "row_count": 1,
                        "table_used": ["t1"], "prompt_chars": 99},
               "meta": {"elapsed_ms": 7}}
        s = router.rule_summary("q", "fakesql", env)
        self.assertIn("fakesql", s)
        self.assertIn("1 行", s)                          # rows 行数保留
        for bad in ("row_count", "table_used", "prompt_chars"):
            self.assertNotIn(bad, s)

    def test_rows_truncated(self):
        env = {"ok": True, "data": {"rows": [{"i": i} for i in range(500)]}, "meta": {}}
        shrunk = router._shrink(env["data"])
        self.assertLessEqual(len(shrunk["rows"]), router.SUMMARY_ROW_LIMIT)
        self.assertGreater(shrunk["_rows_dropped"], 0)

    def test_failure_prompt_keeps_error_verbatim(self):
        env = {"ok": False,
               "error": {"code": "TABLE_NOT_FOUND", "message": "库 'x' 不可用",
                         "hint": "把 db 改成 demo 后重试"},
               "meta": {}}
        msgs = router.failure_messages("q", "fakedb", {"db": "x"}, env)
        user = [m for m in msgs if m["role"] == "user"][0]["content"]
        self.assertIn("TABLE_NOT_FOUND", user)
        self.assertIn("把 db 改成 demo 后重试", user)

    def test_rule_summary_no_llm(self):
        env = {"ok": True, "data": {"rows": [{"a": 1}, {"a": 2}], "db": "demo"},
               "meta": {"elapsed_ms": 7}}
        s = router.rule_summary("q", "fakesql", env)
        self.assertIn("fakesql", s)
        self.assertIn("2 行", s)


class TestTokenEstimate(unittest.TestCase):
    def test_estimate_order(self):
        short = tokens.estimate("a" * 40)
        long = tokens.estimate("a" * 400)
        self.assertLess(short, long)
        self.assertGreaterEqual(tokens.estimate("中文中文中文"), 5)


if __name__ == "__main__":
    unittest.main()
