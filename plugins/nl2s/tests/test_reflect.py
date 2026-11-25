# -*- coding: utf-8 -*-
"""反射控制器（reflect.plan）的决策规则回归。

背景（2026-11-24）：链路上有六道检查，各自为政。
最典型的一次事故是「家用电器有哪些」同时得到两个相反结论：

    empty_repair  →  genuine_empty       「空是真没有数据」
    verify        →  STRUCTURALLY_EMPTY  「不是没数据，是结构问题」

前者先算出来、先被上层信，于是用户看到「共 0 行」。
本文件锁住"谁说了算"：

    实证 > 事实 > 启发式
    verify（实查取值） > exec（真跑了） > sql_review（正则猜） > empty_repair（推理断言）

跑法：
    python -m plugins.nl2s.tests.test_reflect
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, ROOT)

from plugins.nl2s import reflect as R          # noqa: E402


def issue(code, sev="block", msg=None, hint=""):
    return {"code": code, "severity": sev,
            "message": msg or ("%s 的问题" % code), "hint": hint}


def sig(issues=None, blocked=None, empty="", err="", rows=0, tried=0):
    issues = issues if issues is not None else []
    return {
        "verify": {"issues": issues,
                   "blocked": blocked if blocked is not None else bool(issues),
                   "summary": "；".join(i["message"] for i in issues)},
        "empty": {"action": empty},
        "exec": {"error": err, "rows": rows},
        "static": {"problems": []},
        "attempts": {"regenerated": tried},
    }


class AcceptTest(unittest.TestCase):
    def test_clean(self):
        r = R.plan(sig())
        self.assertEqual(r["action"], R.ACCEPT)

    def test_only_warn(self):
        r = R.plan(sig([issue("TRUNCATED", "warn")]))
        self.assertEqual(r["action"], R.ACCEPT)
        self.assertIn("提示级", r["reason"])

    def test_exec_error_goes_to_repair(self):
        """SQL 没跑起来是 repair_sql 的活，reflect 不抢。"""
        r = R.plan(sig(err="Unknown column 'x'"))
        self.assertEqual(r["action"], R.ACCEPT)
        self.assertIn("repair_sql", r["reason"])

    def test_empty_repair_took_over(self):
        """empty_repair 已改写过 SQL 就不再插手——否则破坏
        「改写被拒后不再执行」的不变量（selftest_empty_repair 抓到过）。"""
        for act in ("rewritten_deterministic", "rewritten_llm"):
            r = R.plan(sig([issue("STRUCTURALLY_EMPTY")], empty=act))
            self.assertEqual(r["action"], R.ACCEPT, act)
            self.assertIn("不接管", r["reason"])

    def test_empty_signal_defensive(self):
        """信号缺失时不能炸。"""
        self.assertEqual(R.plan({})["action"], R.ACCEPT)


class AskUserTest(unittest.TestCase):
    def test_value_missing_never_retries(self):
        """过滤值不存在时重生成只会换一个字面量继续猜，
        把「查不到」变成「查到别的」——比空结果更糟。"""
        r = R.plan(sig([issue("VALUE_MISSING", msg="过滤值「家电」不存在")]))
        self.assertEqual(r["action"], R.ASK_USER)
        self.assertIn("家电", r["hint"])


class RegenerateTest(unittest.TestCase):
    def test_structural_empty(self):
        r = R.plan(sig([issue("STRUCTURALLY_EMPTY")]))
        self.assertEqual(r["action"], R.REGENERATE)
        self.assertTrue(r["hint"])
        self.assertIn("STRUCTURALLY_EMPTY", r["reason"])

    def test_empty_no_filter(self):
        r = R.plan(sig([issue("EMPTY_NO_FILTER")]))
        self.assertEqual(r["action"], R.REGENERATE)

    def test_conflict_with_empty_repair(self):
        """核心用例：empty_repair 说"真没数据"，verify 实查后否定它。"""
        s = sig([issue("STRUCTURALLY_EMPTY")], empty="genuine_empty")
        r = R.plan(s)
        self.assertEqual(r["action"], R.REGENERATE)
        self.assertIn("conflict", r)
        self.assertIn("verify", r["conflict"])

    def test_hint_prefers_block(self):
        """hint 取 block 级，不取 warn 级——warn 不该驱动重生成。"""
        s = sig([issue("TRUNCATED", "warn", "被截断"),
                 issue("STRUCTURALLY_EMPTY", "block", "结构为空")])
        r = R.plan(s)
        self.assertIn("结构为空", r["hint"])
        self.assertNotIn("被截断", r["hint"])

    def test_budget_exhausted(self):
        """已经重生成过一次就不再来一次。"""
        r = R.plan(sig([issue("STRUCTURALLY_EMPTY")], tried=1))
        self.assertEqual(r["action"], R.GIVE_UP)
        self.assertIn("1 次", r["reason"])

    def test_custom_budget(self):
        r = R.plan(sig([issue("STRUCTURALLY_EMPTY")], tried=1), max_regenerate=2)
        self.assertEqual(r["action"], R.REGENERATE)


class PriorityTest(unittest.TestCase):
    def test_value_missing_beats_structural(self):
        """同时出现时问用户优先——重生成没法解决"值不存在"。"""
        r = R.plan(sig([issue("STRUCTURALLY_EMPTY"), issue("VALUE_MISSING")]))
        self.assertEqual(r["action"], R.ASK_USER)


if __name__ == "__main__":
    unittest.main(verbosity=2)
