# -*- coding: utf-8 -*-
"""工具循环：预算必须真的管住，且失败不能变成静默错误。

盯五件事：
  1. 模型直接回答 -> 只调 1 次模型；
  2. 调一次工具再回答 -> 2 次模型、1 次执行；
  3. 一直调工具 -> 到上限就停，并且**恰好**多调 1 次做总结（LLM = 步数 + 1）；
  4. 点名不存在的工具 -> 不执行，把可用清单喂回去，不崩；
  5. 工具报错 -> 错误原样回给模型，不吞、不谎报成功。

这些是"预算受限"的全部意义。没有 3 和 4 的断言，
循环很容易变成"模型想调几次就调几次"，成本会失控。
"""
import json
import unittest
from unittest import mock

from . import helpers

loop = __import__("agent_loop")
router = __import__("router")
llm_mod = __import__("llm")


def _manifests():
    from orchestrator import registry
    return registry.manifests(helpers.FAKES_ROOT)


def _ok(data=None):
    return {"ok": True, "data": data or {"rows": [{"n": 1}], "columns": ["n"],
                                         "row_count": 1, "sql": "SELECT 1"},
            "meta": {}}


def _err(code="FAILED"):
    return {"ok": False, "data": {},
            "error": {"code": code, "message": "失败了", "hint": "重试"}}


class TestAgentLoop(unittest.TestCase):
    def setUp(self):
        self.stub = helpers.StubLLM()
        self._orig = router.llm
        router.llm = self.stub
        self.addCleanup(lambda: setattr(router, "llm", self._orig))
        self.ms = _manifests()
        self.execs = []

    def _exec(self, env):
        def fn(plugin, params):
            self.execs.append((plugin, params))
            return env, {"exit_code": 0, "source": "stub"}
        return fn

    def test_direct_answer_uses_one_call(self):
        self.stub.chat_replies = [{"content": "这是直接回答"}]
        r = loop.run("问题", self.ms, execute=self._exec(_ok()))
        self.assertEqual(r["llm_calls"], 1)
        self.assertEqual(r["stopped_by"], "answer")
        self.assertEqual(r["answer"], "这是直接回答")
        self.assertEqual(self.execs, [])

    def test_one_tool_then_answer(self):
        self.stub.chat_replies = [
            helpers.tool_call_message("fakesql", {"db": "demo", "question": "q"}),
            {"content": "基于结果回答"},
        ]
        r = loop.run("问题", self.ms, execute=self._exec(_ok()))
        self.assertEqual(len(self.execs), 1)
        self.assertEqual(r["llm_calls"], 2)
        self.assertEqual(r["stopped_by"], "answer")
        self.assertEqual(r["answer"], "基于结果回答")

    def test_budget_is_hard_and_summary_costs_one_more(self):
        # 模型每次都要求调工具，永远不回答
        self.stub.chat_replies = [
            helpers.tool_call_message("fakesql", {"db": "demo", "question": "q"},
                                      call_id="c%d" % i) for i in range(10)]
        self.stub.text_replies = ["总结文本"]
        r = loop.run("问题", self.ms, max_steps=3, execute=self._exec(_ok()))
        self.assertEqual(len(self.execs), 3, "上限 3 步只能执行 3 次")
        self.assertEqual(r["llm_calls"], 4, "3 次决策 + 1 次总结")
        self.assertEqual(r["stopped_by"], "budget")
        self.assertIn("上限", r["answer"])

    def test_max_steps_config_is_clamped(self):
        with mock.patch.dict("os.environ", {"ORCH_LOOP_MAX_STEPS": "99"}):
            self.assertEqual(loop.config()["max_steps"], loop.HARD_MAX_STEPS)
        with mock.patch.dict("os.environ", {"ORCH_LOOP_MAX_STEPS": "abc"}):
            self.assertEqual(loop.config()["max_steps"], loop.MAX_STEPS)
        with mock.patch.dict("os.environ", {"ORCH_LOOP_MAX_STEPS": "0"}):
            self.assertEqual(loop.config()["max_steps"], 1)

    def test_unknown_tool_is_not_executed(self):
        self.stub.chat_replies = [
            helpers.tool_call_message("no_such_tool", {"x": 1}),
            {"content": "改好了"},
        ]
        r = loop.run("问题", self.ms, execute=self._exec(_ok()))
        self.assertEqual(self.execs, [], "不存在的工具绝对不能执行")
        self.assertEqual(r["steps"][0]["error"], "UNKNOWN_TOOL")
        self.assertEqual(r["answer"], "改好了")
        # 喂回去的提示里要有可用工具清单
        fed = [m for m in self.stub.calls if m["kind"] == "chat"][1]["messages"]
        tool_msgs = [m for m in fed if m.get("role") == "tool"]
        self.assertTrue(tool_msgs)
        self.assertIn("fakesql", tool_msgs[-1]["content"])

    def test_tool_error_is_fed_back(self):
        self.stub.chat_replies = [
            helpers.tool_call_message("fakesql", {"db": "demo", "question": "q"}),
            {"content": "换个问法"},
        ]
        r = loop.run("问题", self.ms, execute=self._exec(_err("BAD_PARAMS")))
        self.assertEqual(len(self.execs), 1)
        fed = [m for m in self.stub.calls if m["kind"] == "chat"][1]["messages"]
        tool_msgs = [m for m in fed if m.get("role") == "tool"]
        self.assertIn("BAD_PARAMS", tool_msgs[-1]["content"])
        self.assertFalse(r["steps"][0]["ok"])

    def test_observation_keeps_rows_but_truncates(self):
        rows = [{"i": i} for i in range(60)]
        obs = loop.observation({"ok": True, "data": {
            "rows": rows, "columns": ["i"], "row_count": 60}})
        self.assertEqual(len(obs["rows"]), loop.OBS_MAX_ROWS)
        self.assertTrue(obs["truncated"])
        self.assertEqual(obs["row_count"], 60)

    def test_observation_masks_pii(self):
        """循环喂回模型的行必须脱敏——hop2/analysis 都做了，这条路不能漏。"""
        env = {"ok": True, "data": {
            "rows": [{"customer_name": "张三", "phone": "13812345678",
                      "receiver_address": "深圳市南山区xx路1号", "n": 1}],
            "columns": ["customer_name", "phone", "receiver_address", "n"],
            "row_count": 1, "sql": "SELECT 1"}}
        obs = loop.observation(env)
        self.assertTrue(obs.get("pii_masked"))
        text = json.dumps(obs, ensure_ascii=False)
        self.assertNotIn("13812345678", text)
        self.assertNotIn("张三", text)
        self.assertNotIn("南山区", text)
        self.assertEqual(obs["rows"][0]["n"], 1)
        # 超长降级到 3 行时也不能退回原始数据
        big = [{"customer_name": "张三%d" % i, "phone": "1381234567%d" % i}
               for i in range(60)]
        obs2 = loop.observation({"ok": True, "data": {
            "rows": big, "columns": ["customer_name", "phone"], "row_count": 60}})
        self.assertNotIn("1381234567", json.dumps(obs2, ensure_ascii=False))

    def test_observation_error_shape(self):
        obs = loop.observation(_err("NO_SCHEMA_FOUND"))
        self.assertFalse(obs["ok"])
        self.assertEqual(obs["error"]["code"], "NO_SCHEMA_FOUND")

    def test_exception_mid_loop_summarizes_instead_of_failing(self):
        """第二步模型挂了，但第一步的数据已经拿到：要总结，不能整次失败。

        这里不用 StubLLM：它的 chat_raises 优先于 chat_replies，
        没法表达"第一次成功、第二次抛错"。用 mock 的 side_effect 序列更直白。
        """
        first = helpers._chat_result(helpers.tool_call_message(
            "fakesql", {"db": "demo", "question": "q"}))
        fake = mock.Mock()
        fake.chat.side_effect = [first, loop.LLMError("boom")]
        fake.text.return_value = {"text": "用已有结果总结", "elapsed_ms": 1,
                                  "via": "stub", "usage": {}, "prompt_chars": 1}
        fake._prompt_chars = lambda msgs: 1
        router.llm = fake
        r = loop.run("问题", self.ms, execute=self._exec(_ok()))
        self.assertEqual(r["stopped_by"], "llm_error")
        self.assertEqual(r["answer"], "用已有结果总结")
        self.assertEqual(len(self.execs), 1, "已有结果不该丢")

    def test_exception_on_first_call_is_raised(self):
        """一条结果都没有时不要假装成功——交给上层说"模型不可用"更准。"""
        fake = mock.Mock()
        fake.chat.side_effect = loop.LLMError("boom")
        router.llm = fake
        with self.assertRaises(loop.LLMError):
            loop.run("问题", self.ms, execute=self._exec(_ok()))


class TestHeuristics(unittest.TestCase):
    """循环依赖的两个判定：多步问句、可用库清单。"""

    def setUp(self):
        self.main = __import__("main")

    def test_multi_step_markers(self):
        yes = [
            "先看各城市订单数，再告诉我最多的城市退款多少",
            "查一下销售额，然后再算同比",
            "分别统计各渠道的订单数和退款数",
            "对比深圳和广州的客单价",
            "第一步查品牌销量，第二步查评分",
        ]
        no = [
            "各城市订单数",
            "本月销售额是多少",
            "退款金额最高的订单号",
            "销售额最高的品牌是哪个",
        ]
        for q in yes:
            self.assertTrue(self.main.looks_multi_step(q), q)
        for q in no:
            self.assertFalse(self.main.looks_multi_step(q), q)

    def test_known_dbs_reads_catalog(self):
        dbs = self.main.known_dbs()
        self.assertIn("excel_import", dbs, dbs)
        self.assertTrue(all(isinstance(x, str) and x for x in dbs))

    def test_db_hint_only_on_schema_error(self):
        nf = {"ok": False, "error": {"code": "NO_SCHEMA_FOUND", "hint": "x"}}
        out = self.main._with_db_hint(nf, ("db_a", "db_b"))
        self.assertIn("db_a", out["error"]["hint"])
        # 其它错误不该被改写，避免把真正的原因盖掉
        other = {"ok": False, "error": {"code": "SQL_FAILED", "hint": "x"}}
        self.assertEqual(self.main._with_db_hint(other, ("db_a",))["error"]["hint"], "x")
        ok = {"ok": True, "data": {}}
        self.assertIs(self.main._with_db_hint(ok, ("db_a",)), ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
