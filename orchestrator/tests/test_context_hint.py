# -*- coding: utf-8 -*-
"""轻量会话背景（context_hint）注入决策/总结 prompt 的注入点测试。离线，不调 LLM。

回归背景：2026-11-21 改动——非追问的独立问题也带一段"此前聊过什么"，
经 system 通道注入（不拼进用户指令，避免污染 nl2s 的 BM25/FAQ 词法匹配）。
"""
import unittest

from . import helpers  # noqa: F401  先 import：把 orchestrator 目录放进 sys.path

router = __import__("router")


MANIFESTS = {
    "fakesql": {"summary": "查数", "when_to_use": "要数据时",
                "params": {"db": {"type": "string", "required": True,
                                  "desc": "库名"},
                           "question": {"type": "string", "required": True,
                                        "desc": "用户原话"}}},
}

HINT = "此前聊过：「每个城市有多少订单」，最近一次返回 5 行（列：城市, 订单数）"


class TestDecisionMessagesHint(unittest.TestCase):
    def test_no_hint_unchanged(self):
        """不传 hint 时 system 必须与原 DECISION_SYSTEM 完全一致（零回归）。"""
        msgs = router.decision_messages("本月销售额", MANIFESTS, [])
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["content"], router.DECISION_SYSTEM)
        self.assertIn("本月销售额", msgs[1]["content"])

    def test_hint_in_system_not_in_user(self):
        """hint 进 system 段且带护栏句；用户指令保持原样。"""
        msgs = router.decision_messages("按销售额排序", MANIFESTS, [],
                                        context_hint=HINT)
        sysc = msgs[0]["content"]
        self.assertIn(router.HINT_GUARD_DECISION[:30], sysc)
        self.assertIn(HINT, sysc)
        self.assertTrue(sysc.startswith("你是调度器"))
        user = msgs[1]["content"]
        self.assertIn("按销售额排序", user)
        self.assertNotIn(HINT, user)
        self.assertNotIn("会话背景说明", user)

    def test_hint_with_history_order(self):
        """history 仍在 system 之后、指令之前；hint 只出现在 system 里。"""
        hist = [{"role": "user", "content": "各城市订单数"},
                {"role": "assistant", "content": "返回 5 行"}]
        msgs = router.decision_messages("那广州呢", MANIFESTS, [],
                                        history=hist, context_hint=HINT)
        self.assertEqual([m["role"] for m in msgs],
                         ["system", "user", "assistant", "user"])
        self.assertIn(HINT, msgs[0]["content"])

    def test_hint_capped_at_400(self):
        msgs = router.decision_messages("q", MANIFESTS, [],
                                        context_hint="背" * 1000)
        self.assertIn("背" * 400, msgs[0]["content"])
        self.assertNotIn("背" * 401, msgs[0]["content"])


class TestSummaryMessagesHint(unittest.TestCase):
    def _env(self):
        return {"meta": {"elapsed_ms": 12}, "data": {"rows": [{"a": 1}]}}

    def test_no_hint_unchanged(self):
        msgs = router.summary_messages("解读一下", "fakesql", self._env())
        self.assertEqual(msgs[0]["content"], router.SUMMARY_SYSTEM)

    def test_hint_in_system(self):
        msgs = router.summary_messages("解读一下", "fakesql", self._env(),
                                       context_hint=HINT)
        sysc = msgs[0]["content"]
        self.assertIn(router.HINT_GUARD_SUMMARY[:20], sysc)
        self.assertIn(HINT, sysc)
        # 数据仍在 user 消息里
        self.assertIn("插件结果", msgs[1]["content"])


class TestSignaturePassthrough(unittest.TestCase):
    """decide / summarize / _json_fallback 签名可接收 context_hint（默认空，兼容旧调用）。"""

    def test_decide_accepts_hint_without_llm(self):
        # 只验证签名与 messages 组装路径（decide 在调 LLM 前先组装 msgs），
        # 这里不真调 decide，而是直接检查函数签名。
        import inspect
        sig = inspect.signature(router.decide)
        self.assertIn("context_hint", sig.parameters)
        self.assertEqual(sig.parameters["context_hint"].default, "")
        sig2 = inspect.signature(router.summarize)
        self.assertIn("context_hint", sig2.parameters)
        sig3 = inspect.signature(router._json_fallback)
        self.assertIn("context_hint", sig3.parameters)


class TestRuleRouterGate(unittest.TestCase):
    """有背景时：完整问句仍走规则（保延迟），省略式才让给 LLM。"""

    def test_full_question_still_uses_rules_with_hint(self):
        main = __import__("main")
        self.assertTrue(main._should_try_rules(
            True, [], "此前聊过：「每个城市的订单数」",
            "订单 SO202601050001 什么状态"))
        self.assertTrue(main._should_try_rules(
            True, [], "此前聊过：x", "excel_import 库里各渠道的销售额是多少"))

    def test_elliptical_question_skips_rules_with_hint(self):
        main = __import__("main")
        for q in ("按销售额排序", "那广州呢", "去掉退款", "各渠道再来一次"):
            self.assertFalse(main._should_try_rules(
                True, [], "此前聊过：x", q), q)

    def test_no_hint_or_history_rules_as_before(self):
        main = __import__("main")
        self.assertTrue(main._should_try_rules(True, [], "", "随便问"))
        self.assertFalse(main._should_try_rules(True, [{"role": "user"}], "", "追问"))
        self.assertTrue(main._should_try_rules(True, [], "", "问", degraded=True))

    def test_looks_elliptical_thresholds(self):
        route = __import__("route")
        self.assertTrue(route.looks_elliptical("按销售额排序"))
        self.assertTrue(route.looks_elliptical("那广州呢"))
        self.assertTrue(route.looks_elliptical("各渠道"))          # 短句
        self.assertFalse(route.looks_elliptical(
            "订单 SO202601050001 现在是什么状态"))
        self.assertFalse(route.looks_elliptical(""))


if __name__ == "__main__":
    unittest.main()

