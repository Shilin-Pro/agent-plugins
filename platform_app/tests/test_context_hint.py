# -*- coding: utf-8 -*-
"""build_context_hint：非追问轮的轻量会话背景（2026-11-21 新增）。

回归背景：is_followup 宁丢不错，省略式问句（「按销售额排序」）
被判成独立问题后上文全丢。本测试保证背景串只含事实
（问过什么 + 结果形状），且空会话/纯用户轮/超长等各种边界都有明确行为。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from platform_app import context as ctx  # noqa: E402


def msg(role, content, meta=None):
    m = {"role": role, "content": content}
    if meta is not None:
        m["meta"] = meta
    return m


class TestBuildContextHint(unittest.TestCase):
    def test_empty_messages(self):
        self.assertEqual(ctx.build_context_hint([]), "")
        self.assertEqual(ctx.build_context_hint(None), "")

    def test_basic_question_and_shape(self):
        msgs = [msg("user", "每个城市有多少订单"),
                msg("assistant", "已查到 5 个城市", meta={"envelope": {"data": {
                    "rows": [{"城市": "广州"}, {"城市": "深圳"}],
                    "columns": ["城市", "订单数"]}}})]
        h = ctx.build_context_hint(msgs)
        self.assertIn("每个城市有多少订单", h)
        self.assertIn("此前聊过", h)
        self.assertIn("2 行", h)
        self.assertIn("城市, 订单数", h)

    def test_only_user_turns_no_assistant(self):
        """纯用户轮（ assistant 还没回）也要能出背景。"""
        h = ctx.build_context_hint([msg("user", "本月销售额")])
        self.assertIn("本月销售额", h)
        self.assertNotIn("最近一次返回", h)

    def test_max_turns(self):
        msgs = [msg("user", "问题一"), msg("user", "问题二"),
                msg("user", "问题三")]
        h = ctx.build_context_hint(msgs)
        self.assertIn("问题三", h)
        self.assertIn("问题二", h)
        self.assertNotIn("问题一", h)

    def test_duplicate_questions_deduped(self):
        msgs = [msg("user", "本月销售额"), msg("user", "本月销售额")]
        h = ctx.build_context_hint(msgs)
        self.assertEqual(h.count("「本月销售额」"), 1)

    def test_truncated_to_budget(self):
        long_q = "这是一个非常长的问题" * 30
        h = ctx.build_context_hint([msg("user", long_q)])
        self.assertLessEqual(len(h), ctx.HINT_CHARS)

    def test_shape_uses_recent_assistant_only(self):
        """列名取自最近一次有数据的 assistant，不是第一轮的。"""
        msgs = [msg("user", "问题一"),
                msg("assistant", "ok", meta={"envelope": {"data": {
                    "rows": [{"a": 1}], "columns": ["旧列"]}}}),
                msg("user", "问题二"),
                msg("assistant", "ok", meta={"envelope": {"data": {
                    "rows": [{"x": 1}, {"x": 2}], "columns": ["新列"]}}})]
        h = ctx.build_context_hint(msgs)
        self.assertIn("新列", h)
        self.assertNotIn("旧列", h)


if __name__ == "__main__":
    unittest.main()
