# -*- coding: utf-8 -*-
"""LLM 稳定性参数（core 侧）：思考关闭 + 温度/seed 策略。

背景（用户 2026-11-21 问）：LLM 层是不是都关了思考模式、把温度和 seed 调稳了？
审计结论：
  - 全系统只有两处真实 HTTP 入口：`excel2mysql._call_llm` 与
    `orchestrator.llm.chat`，其余插件/平台都走它们（或走 core）。
  - 两处都必须按供应商分流：
      DeepSeek 官方：thinking={"type":"disabled"}、temperature=0，
                     不发 seed/top_k（官方不支持）
      第三方网关：  enable_thinking=False、temperature=0、top_p=1、
                     top_k=1、seed=42（服务端拒绝时运行时去掉重试）
这里有断言钉死 core 的行为，避免以后改配置悄悄漂移。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(os.path.dirname(ROOT), "excel2mysql"))

import excel2mysql as core  # noqa: E402

CFG_DS = {"api_base": "https://api.deepseek.com", "api_key": "sk-test",
          "model": "deepseek-flash", "timeout": 60, "deterministic": True,
          "seed": 42, "max_tokens": 1000, "temperature": 0.7,
          "enable_thinking": False}
CFG_GW = dict(CFG_DS, api_base="https://my-gateway.example.com/v1")


class CorePayloadTest(unittest.TestCase):
    def setUp(self):
        self._orig = core.LLM_CONFIG
        self.addCleanup(lambda: setattr(core, "LLM_CONFIG", self._orig))

    def _payload(self, cfg, **kw):
        core.LLM_CONFIG = dict(cfg)
        return core.llm_payload([{"role": "user", "content": "hi"}], **kw)

    def test_official_thinking_off_and_greedy(self):
        p = self._payload(CFG_DS)
        self.assertEqual(p["thinking"], {"type": "disabled"})
        self.assertEqual(p["temperature"], 0, "关闭思考时必须贪婪解码")
        for k in ("enable_thinking", "top_k", "seed",
                  "presence_penalty", "frequency_penalty", "n"):
            self.assertNotIn(k, p, "DeepSeek 官方没有字段 %s，发了会被静默忽略" % k)

    def test_official_v1_alias_still_official(self):
        p = self._payload(dict(CFG_DS, api_base="https://api.deepseek.com/v1"))
        self.assertEqual(p["thinking"], {"type": "disabled"})
        self.assertNotIn("seed", p)

    def test_official_thinking_on_has_effort_no_temperature(self):
        p = self._payload(dict(CFG_DS, enable_thinking=True))
        self.assertEqual(p["thinking"], {"type": "enabled"})
        self.assertIn("reasoning_effort", p)
        self.assertNotIn("temperature", p, "思考模式下 temperature 不生效，不发")

    def test_official_deterministic_off_uses_temp(self):
        p = self._payload(dict(CFG_DS, deterministic=False))
        self.assertEqual(p["temperature"], 0.7)
        self.assertEqual(p["thinking"], {"type": "disabled"})

    def test_gateway_deterministic_off_and_seed(self):
        p = self._payload(CFG_GW)
        self.assertEqual(p["enable_thinking"], False)
        self.assertEqual(p["temperature"], 0, "确定性模式网关也必须 temp=0")
        self.assertEqual(p["seed"], 42)
        self.assertEqual(p["top_k"], 1)
        self.assertEqual(p["top_p"], 1)
        self.assertEqual(p["n"], 1)

    def test_gateway_deterministic_off(self):
        p = self._payload(dict(CFG_GW, deterministic=False))
        self.assertEqual(p["temperature"], 0.7)
        self.assertNotIn("seed", p)
        self.assertNotIn("top_k", p)

    def test_is_deepseek_detection(self):
        core.LLM_CONFIG = dict(CFG_DS)
        self.assertTrue(core.is_deepseek())
        self.assertTrue(core.is_deepseek("https://api.deepseek.com/v1"))
        self.assertFalse(core.is_deepseek("https://my-gateway.example.com/v1"))

    def test_max_tokens_override(self):
        p = self._payload(CFG_DS, max_tokens=123)
        self.assertEqual(p["max_tokens"], 123)


class CallSiteRoutingTest(unittest.TestCase):
    """所有文本 LLM 调用点必须落到统一 builder（不各写一套参数）。"""

    def test_nl2s_db_call_llm_delegates_to_core(self):
        from plugins.nl2s import db as nldb
        from unittest import mock
        with mock.patch.object(core, "_call_llm", return_value="ok") as m:
            out = nldb.call_llm([{"role": "user", "content": "hi"}])
        self.assertEqual(out, "ok")
        self.assertTrue(m.called, "nl2s 的 call_llm 必须复用 core._call_llm")

    def test_orchestrator_text_delegates_to_core(self):
        from orchestrator import llm
        from unittest import mock
        with mock.patch.object(core, "_call_llm", return_value="ok"):
            r = llm.text([{"role": "user", "content": "hi"}])
        self.assertEqual(r["via"], "core._call_llm")


if __name__ == "__main__":
    unittest.main(verbosity=2)
