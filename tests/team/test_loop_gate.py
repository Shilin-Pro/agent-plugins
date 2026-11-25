# -*- coding: utf-8 -*-
"""循环模式写闸门（P0，2026-11-25）。

背景（实测确认的地雷）
----------------------
agent_loop.run() 在 ORCH_AGENT_LOOP=1 时对每一步**直接执行**工具调用，
而平台的 GATE.needs_confirm 在 orch.handle 返回**之后**才判。结果：
循环内部调了 dml/e2s import，写操作已经落库，平台却完全没看到——
写确认闸门被整条绕过，RBAC 与库级校验同样失效。

修法（本文件锁死的行为）
------------------------
1. agent_loop.run(guard=...) 在执行前调用 guard(plugin, params)；
   返回 False 或抛异常 ⇒ 本次不执行（fail-closed）。
2. 被拦时 stopped_by="need_confirm"、guard_blocked=True、
   decision 带 {action,plugin,params,hop:"loop"}，供平台建确认卡。
3. 平台侧（server）看到 loop 结果但 decision 缺失时拒绝执行
   （DECISION_MISSING），不再把"没决策"当成"读操作放行"。

四例对应四类决策：允许 / 拒绝 / 缺失 / 异常。
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
for _p in (_ROOT, os.path.join(_ROOT, "orchestrator")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

from orchestrator.tests import helpers  # noqa: E402

loop = __import__("agent_loop")
router = __import__("router")


def _manifests():
    from orchestrator import registry
    return registry.manifests(helpers.FAKES_ROOT)


def _ok():
    return {"ok": True, "data": {"rows": [{"n": 1}], "columns": ["n"],
                                 "row_count": 1, "sql": "SELECT 1"},
            "meta": {}}


class _Stub(helpers.StubLLM):
    pass


class LoopGateTest(unittest.TestCase):
    """四例：允许 / 拒绝 / 缺失 / 异常。"""

    def setUp(self):
        self.stub = _Stub()
        self._orig = router.llm
        router.llm = self.stub
        self.addCleanup(lambda: setattr(router, "llm", self._orig))
        self.ms = _manifests()
        self.execs = []

    def _exec(self, env=None):
        env = env or _ok()

        def fn(plugin, params):
            self.execs.append((plugin, params))
            return env, {"exit_code": 0, "source": "stub"}
        return fn

    # ---------------------------------------------------------- 1. 允许
    def test_allow_read_runs_without_gate(self):
        """nl2s 读请求：guard 判不需确认，正常执行一次。"""
        self.stub.chat_replies = [
            helpers.tool_call_message("fakedb", {"q": "x"}),
            {"content": "答完了"},
        ]
        r = loop.run("问题", self.ms, execute=self._exec(),
                     guard=lambda p, x: True)
        self.assertEqual(len(self.execs), 1, "读请求应执行一次")
        self.assertEqual(self.execs[0][0], "fakedb")
        self.assertFalse(r.get("guard_blocked"))
        self.assertIsNone(r.get("needs_confirm"))
        self.assertEqual(r["stopped_by"], "answer")

    # ---------------------------------------------------------- 2. 拒绝
    def test_reject_write_never_executes(self):
        """dml 写请求：guard 判需确认 ⇒ 一次都不许执行。"""
        self.stub.chat_replies = [
            helpers.tool_call_message(
                "fakesql", {"db": "d", "task": "order_ship",
                             "params": {"order_id": 1}}),
        ]
        r = loop.run("把订单1发货", self.ms, execute=self._exec(),
                     guard=lambda p, x: False)
        self.assertEqual(self.execs, [], "写操作绝不能在循环里执行")
        self.assertTrue(r.get("guard_blocked"))
        self.assertEqual(r["stopped_by"], "need_confirm")
        step = r["steps"][-1]
        self.assertEqual(step.get("error"), "WRITE_CONFIRM_REQUIRED")
        # 决策必须交回平台，否则平台建不了确认卡
        d = r.get("decision") or {}
        self.assertEqual(d.get("plugin"), "fakesql")
        self.assertEqual(d.get("hop"), "loop")
        self.assertIn("params", d)

    # ---------------------------------------------------- 4. 异常（fail-closed）
    def test_guard_exception_is_fail_closed(self):
        """guard 自己炸了：按需确认处理，仍然不执行。"""
        def boom(plugin, params):
            raise RuntimeError("gate 内部错误")

        self.stub.chat_replies = [
            helpers.tool_call_message("fakesql", {"db": "d", "task": "x",
                                                   "params": {}}),
        ]
        r = loop.run("写操作", self.ms, execute=self._exec(), guard=boom)
        self.assertEqual(self.execs, [], "guard 异常时不许执行")
        self.assertTrue(r.get("guard_blocked"))
        self.assertEqual(r["stopped_by"], "need_confirm")
        reason = (r.get("needs_confirm") or {}).get("reason") or ""
        self.assertIn("guard_error", reason, reason)
        # 决策照样要交回去，平台好建卡
        self.assertEqual((r.get("decision") or {}).get("plugin"), "fakesql")

    # ---------------------------------------------------- 3. 决策缺失（平台侧）
    def test_missing_decision_blocks_execution(self):
        """平台拿到 loop 结果却没有 decision：拒绝执行（纵深防御）。

        这条锁的是 server.py 里的 DECISION_MISSING 分支——曾经 decision=None
        时 plugin=None，平台所有闸门全部跳过，而循环内部可能已经写完了。
        这里用与 server 同构的判定函数验证语义，不起 HTTP 服务。
        """
        def should_block(res):
            """与 platform_app/server.py 的判定保持一致。"""
            plugin = (res.get("decision") or {}).get("plugin")
            return bool(res.get("loop") and not plugin and res.get("steps"))

        # 缺决策 + 有执行痕迹 ⇒ 必须拦
        self.assertTrue(should_block({
            "loop": True, "decision": None,
            "steps": [{"step": 1, "plugin": "dml", "ok": True}],
        }))
        # 有决策 ⇒ 正常放行（由后续 GATE 判）
        self.assertFalse(should_block({
            "loop": True,
            "decision": {"plugin": "dml", "params": {}},
            "steps": [{"step": 1, "plugin": "dml", "ok": True}],
        }))
        # 纯对话（没执行任何步骤）⇒ 不该误拦
        self.assertFalse(should_block({
            "loop": True, "decision": {"plugin": None}, "steps": [],
        }))


if __name__ == "__main__":
    unittest.main(verbosity=2)
