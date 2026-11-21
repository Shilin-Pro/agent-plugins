# -*- coding: utf-8 -*-
"""LLM 熔断器与降级面（审计 C7）。

覆盖三块：
  1. 共享熔断器的三态状态机（CLOSED/OPEN/HALF_OPEN，对标 pybreaker 语义）
  2. orchestrator.llm 的接入：连续失败 → 熔断快失败 → 冷却后半开探测恢复
  3. 降级面：llm.text() 在 core 挂掉时回落 chat()，熔断下整条链路秒级失败

全部离线：不发真实 HTTP，用 monkeypatch 替换 _post_once / core / config。
"""
import os
import sys
import time
import unittest

from . import helpers  # noqa: F401  负责 sys.path

# 共享熔断器在 excel2mysql 目录下，先挂进 sys.path 再 import
E2M_DIR = os.path.abspath(os.path.join(helpers.PROJECT_ROOT, "..", "excel2mysql"))
if E2M_DIR not in sys.path:
    sys.path.insert(0, E2M_DIR)

llm = __import__("llm")
if helpers.ORCH_DIR not in sys.path:
    sys.path.insert(0, helpers.ORCH_DIR)
import llm_breaker  # noqa: E402


def _fresh_local_breaker():
    """让 llm.py 走本地兜底熔断（不碰共享模块的全局状态），并关掉重试。"""
    llm._BREAKER_TRIED = True
    llm._BREAKER_MOD = None
    llm.RETRIES = 0
    with llm._LOCAL_LOCK:
        llm._LOCAL["fails"] = []
        llm._LOCAL["open_until"] = 0.0
        llm._LOCAL["reason"] = ""
        llm._LOCAL["probing"] = False


def _stub_config():
    """chat() 开头要读配置；给一个不带真实密钥的 stub，避免依赖 .env。"""
    llm._CFG = {"base": "http://127.0.0.1:1", "key": "sk-stub", "model": "stub",
                "timeout": 5, "max_tokens": 10, "deterministic": False,
                "seed": 0, "temperature": 0.0, "source": "stub"}


def _restore_llm_module():
    """恢复共享熔断器与真实配置，别把别的测试带进本地兜底。"""
    llm._BREAKER_TRIED = False
    llm._BREAKER_MOD = None
    llm._CFG = None


class TestBreakerStateMachine(unittest.TestCase):
    """直接测共享模块的三态语义。"""

    def _mk(self, threshold=3, hold_s=0.05, window_s=60):
        return llm_breaker.CircuitBreaker("t", threshold=threshold,
                                          window_s=window_s, hold_s=hold_s)

    def test_closed_below_threshold(self):
        b = self._mk(threshold=5)
        for i in range(4):
            b.check()
            b.fail("模拟失败 %d" % i)
        st = b.status()
        self.assertFalse(st["open"])
        self.assertEqual(st["recent_failures"], 4)

    def test_opens_at_threshold_then_rejects_fast(self):
        b = self._mk(threshold=3, hold_s=60)
        for i in range(3):
            b.check()
            b.fail("失败 %d" % i)
        with self.assertRaises(llm_breaker.BreakerOpen) as ctx:
            b.check()
        self.assertGreater(ctx.exception.wait_s, 0)
        self.assertIn("熔断", str(ctx.exception))
        st = b.status()
        self.assertTrue(st["open"])
        self.assertEqual(st["recent_failures"], 0)   # 触发后清零

    def test_window_sliding_forgets_old_failures(self):
        b = self._mk(threshold=3, window_s=0.05, hold_s=60)
        for i in range(2):
            b.check()
            b.fail("失败 %d" % i)
        time.sleep(0.08)                             # 窗口滑过，旧失败不再计数
        b.check()
        b.fail("新失败")
        self.assertFalse(b.status()["open"])

    def test_half_open_single_probe(self):
        b = self._mk(threshold=2, hold_s=0.05)
        b.check(); b.fail("x1")
        b.check(); b.fail("x2")
        self.assertTrue(b.status()["open"])
        time.sleep(0.08)                             # 冷却到期
        probe1 = b.check()
        self.assertEqual(probe1, "half_open")
        # 第二个并发请求拿不到探测名额，继续被拒
        with self.assertRaises(llm_breaker.BreakerOpen):
            b.check()

    def test_probe_success_closes(self):
        b = self._mk(threshold=2, hold_s=0.05)
        b.check(); b.fail("x1")
        b.check(); b.fail("x2")
        time.sleep(0.08)
        probe = b.check()
        b.ok(probe_state=probe)
        self.assertFalse(b.status()["open"])
        b.check()                                    # 恢复后正常放行

    def test_probe_failure_reopens(self):
        b = self._mk(threshold=2, hold_s=0.05)
        b.check(); b.fail("x1")
        b.check(); b.fail("x2")
        time.sleep(0.08)
        probe = b.check()
        b.fail("探测还是失败", probe_state=probe)
        self.assertTrue(b.status()["open"])
        with self.assertRaises(llm_breaker.BreakerOpen):
            b.check()


class TestLLMIntegration(unittest.TestCase):
    """orchestrator.llm 接入熔断后的行为（走本地兜底，隔离可控）。"""

    def setUp(self):
        _fresh_local_breaker()
        _stub_config()

    def tearDown(self):
        _restore_llm_module()

    def _trip_breaker(self):
        """连续失败打满阈值，返回原 _post_once。"""
        orig = llm._post_once

        def boom(payload, timeout):
            raise llm.LLMError("网络错误: ConnectionReset", status=None)

        llm._post_once = boom
        for i in range(llm.BREAKER_THRESHOLD):
            with self.assertRaises(llm.LLMError):
                llm.chat([{"role": "user", "content": "q"}])
        return orig

    def test_breaker_trips_after_threshold(self):
        orig = self._trip_breaker()
        try:
            self.assertTrue(llm.breaker_status()["open"])
            calls = {"n": 0}

            def counting(payload, timeout):
                calls["n"] += 1
                raise llm.LLMError("网络错误", status=None)

            llm._post_once = counting
            t0 = time.time()
            with self.assertRaises(llm.LLMError) as ctx:
                llm.chat([{"role": "user", "content": "q"}])
            self.assertIn("熔断", str(ctx.exception))
            self.assertEqual(calls["n"], 0)          # 零外呼，立刻拒绝
            self.assertLess(time.time() - t0, 1.0)   # 快失败，不消耗重试
        finally:
            llm._post_once = orig

    def test_half_open_probe_recovers(self):
        orig = self._trip_breaker()
        try:
            # 模拟冷却到期
            with llm._LOCAL_LOCK:
                llm._LOCAL["open_until"] = time.time() - 0.01
            # 服务"恢复"：换成一个必成功的假 _post_once（不能还原真实的，
            # 否则会真的去连 stub config 里的 127.0.0.1:1）
            def ok_resp(payload, timeout):
                return {"choices": [{"message": {"content": "ok"},
                                     "finish_reason": "stop"}],
                        "model": "stub", "usage": {}, "id": "t"}

            llm._post_once = ok_resp
            r = llm.chat([{"role": "user", "content": "q"}])
            self.assertEqual(r["model"], "stub")
            self.assertFalse(llm.breaker_status()["open"])
        finally:
            llm._post_once = orig

    def test_probe_failure_keeps_breaker_open(self):
        orig = self._trip_breaker()
        try:
            with llm._LOCAL_LOCK:
                llm._LOCAL["open_until"] = time.time() - 0.01
            # 半开探测仍然失败 → 重新熔断
            with self.assertRaises(llm.LLMError):
                llm.chat([{"role": "user", "content": "q"}])
            st = llm.breaker_status()
            self.assertTrue(st["open"])
            self.assertGreater(st["wait_s"], 0)
        finally:
            llm._post_once = orig

    def test_text_falls_back_to_chat_and_respects_breaker(self):
        """core 挂掉时 text() 回落 chat()；熔断开启时整条链路秒级失败。

        这就是 C7 的原始场景：以前只有 hop1 有熔断，总结/分析走 core
        时各自等满 60~120s 超时。
        """
        orig = self._trip_breaker()
        fake_core = type("FakeCore", (), {})()

        def core_boom(messages, timeout=None):
            raise RuntimeError("LLM 服务熔断中（约 30s 后自动恢复）")

        fake_core._call_llm = core_boom
        orig_core = llm._core
        llm._core = lambda: fake_core
        try:
            t0 = time.time()
            with self.assertRaises(llm.LLMError) as ctx:
                llm.text([{"role": "user", "content": "q"}], timeout=5)
            self.assertIn("熔断", str(ctx.exception))
            self.assertLess(time.time() - t0, 2.0, "熔断下 text() 应秒级失败")
        finally:
            llm._post_once = orig
            llm._core = orig_core

    def test_breaker_status_shape(self):
        st = llm.breaker_status()
        for k in ("open", "wait_s", "reason", "recent_failures",
                  "threshold", "hold_s", "backend"):
            self.assertIn(k, st)
        self.assertEqual(st["backend"], "local")     # setUp 里强制本地兜底


class TestSharedModuleWiring(unittest.TestCase):
    """共享熔断器能被两边加载，且是同一个实例（状态互通）。"""

    def test_orchestrator_uses_shared_breaker(self):
        _restore_llm_module()                        # 允许重新探测共享模块
        mod = llm._get_breaker_mod()
        self.assertIsNotNone(mod, "共享熔断器加载失败，nl2s/core 路径将不受保护")
        self.assertEqual(llm.breaker_status()["backend"], "shared")

    def test_same_instance_from_two_paths(self):
        # orchestrator 与直接 import 拿到的必须是同一份状态
        mod = llm._get_breaker_mod()
        self.assertIs(mod.LLM_BREAKER, llm_breaker.LLM_BREAKER)

    def test_core_wrapper_failures_are_recorded(self):
        """excel2mysql.core._call_llm 的失败要进共享熔断器的窗口。

        不真调云端：把 LLM_CONFIG 临时指向必连不上的地址（端口 1）。
        """
        import importlib
        e2m_dir = os.path.abspath(os.path.join(helpers.PROJECT_ROOT,
                                               "..", "excel2mysql"))
        if e2m_dir not in sys.path:
            sys.path.insert(0, e2m_dir)
        try:
            core = importlib.import_module("excel2mysql")
        except Exception as e:  # noqa: BLE001
            raise unittest.SkipTest("excel2mysql 依赖不可用（%s），跳过" % e)

        b = llm_breaker.LLM_BREAKER
        before = b.status()
        old = dict(core.LLM_CONFIG)
        try:
            core.LLM_CONFIG["api_key"] = "sk-test-not-real"
            core.LLM_CONFIG["api_base"] = "http://127.0.0.1:1"
            core.LLM_CONFIG["timeout"] = 2
            with self.assertRaises(Exception):
                core._call_llm([{"role": "user", "content": "hi"}])
            after = b.status()
            # 失败入窗口；若恰好攒满阈值则直接 open
            self.assertTrue(after["recent_failures"] == before["recent_failures"] + 1
                            or after["open"],
                            "core 的失败应被记入共享熔断器（before=%s after=%s）"
                            % (before, after))
        finally:
            core.LLM_CONFIG.clear()
            core.LLM_CONFIG.update(old)


if __name__ == "__main__":
    unittest.main(verbosity=2)
