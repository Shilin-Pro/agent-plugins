# -*- coding: utf-8 -*-
"""请求体构造：DeepSeek 官方与「OpenAI 兼容网关」不能共用一套参数。

为什么值得单独测
----------------
参数发错**多数不会报错**（未识别字段被静默忽略），所以线上看不出问题，
但会带来两个真麻烦：
  1. 思考开关写成 enable_thinking（阿里系字段），官方端点上等于没开/没关，
     排查时会以为"配了但不生效"；
  2. top_k / seed 在官方文档里根本没有，presence/frequency_penalty 已标废弃，
     留着只会让请求看起来像乱配。

用固定配置直接断言 payload，不连网。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from orchestrator import llm  # noqa: E402

BASE_DS = {"base": "https://api.deepseek.com", "key": "sk-test",
           "model": "deepseek-flash", "timeout": 60, "max_tokens": 1000,
           "deterministic": True, "seed": 42, "temperature": 0.7,
           "enable_thinking": False, "source": "test"}
BASE_GW = dict(BASE_DS, base="https://my-gateway.example.com/v1")


class TestPayload(unittest.TestCase):
    def setUp(self):
        self._orig = llm._CFG
        self.addCleanup(lambda: setattr(llm, "_CFG", self._orig))

    def _payload(self, cfg, **kw):
        llm._CFG = dict(cfg)
        return llm.build_payload([{"role": "user", "content": "hi"}], **kw)

    def test_deepseek_uses_official_fields(self):
        p = self._payload(BASE_DS)
        self.assertEqual(p["thinking"], {"type": "disabled"})
        self.assertNotIn("enable_thinking", p, "官方没有这个字段")
        self.assertNotIn("top_k", p, "官方没有 top_k")
        self.assertNotIn("seed", p, "官方没有 seed")
        self.assertNotIn("presence_penalty", p, "官方已废弃")
        self.assertNotIn("n", p, "官方文档未列 n")
        self.assertEqual(p["temperature"], 0, "确定性模式仍要 temp=0")

    def test_deepseek_thinking_on(self):
        cfg = dict(BASE_DS, enable_thinking=True)
        p = self._payload(cfg)
        self.assertEqual(p["thinking"], {"type": "enabled"})
        self.assertIn("reasoning_effort", p)
        self.assertNotIn("temperature", p, "思考模式下 temperature 不生效，不发")

    def test_deepseek_keeps_tools(self):
        p = self._payload(BASE_DS, tools=[{"type": "function"}], tool_choice="auto")
        self.assertIn("tools", p)
        self.assertEqual(p["tool_choice"], "auto")

    def test_gateway_keeps_legacy_params(self):
        p = self._payload(BASE_GW)
        self.assertIn("enable_thinking", p)
        self.assertIn("top_k", p)
        self.assertIn("seed", p)
        self.assertEqual(p["top_p"], 1)
        self.assertEqual(p["temperature"], 0,
                         "确定性模式下网关也必须贪婪解码（回归：曾漏设 temp=0）")

    def test_gateway_deterministic_off_uses_configured_temperature(self):
        p = self._payload(dict(BASE_GW, deterministic=False, enable_thinking=True))
        self.assertEqual(p["temperature"], 0.7)
        self.assertNotIn("top_k", p)
        self.assertNotIn("seed", p)
        self.assertTrue(p["enable_thinking"])

    def test_deepseek_deterministic_off_uses_configured_temperature(self):
        p = self._payload(dict(BASE_DS, deterministic=False))
        self.assertEqual(p["temperature"], 0.7)
        self.assertEqual(p["thinking"], {"type": "disabled"})

    def test_is_deepseek_detection(self):
        llm._CFG = dict(BASE_DS)
        self.assertTrue(llm.is_deepseek())
        self.assertTrue(llm.is_deepseek("https://api.deepseek.com/v1"))
        llm._CFG = dict(BASE_GW)
        self.assertFalse(llm.is_deepseek())

    def test_v1_alias_still_treated_as_official(self):
        """官方说 /v1 只是 OpenAI 兼容别名，仍是官方端点，参数要按官方来。"""
        p = self._payload(dict(BASE_DS, base="https://api.deepseek.com/v1"))
        self.assertEqual(p["thinking"], {"type": "disabled"})
        self.assertNotIn("top_k", p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
