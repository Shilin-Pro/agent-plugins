# -*- coding: utf-8 -*-
"""滑动窗口：多轮对话的上下文保留（2026-11-24 重写 build_history）。

原来的做法是「取最近 4 轮 → 拼串 → 超 3000 字符从最早 pop」，三个毛病：
  1. pop 到 assistant 开头时 role 交替被破坏；
  2. 最早的话题（主题锚点）最先被丢；
  3. 每轮都塞 800 字数据 JSON，4 轮就吃满预算。

新结构：锚点（永久） + 摘要（被挤出的轮次） + 最近轮（预算内从近往远装）。

本测试锁住这四条，外加"边界不能崩"。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from platform_app import context as ctx  # noqa: E402


def msg(role, content, rows=None, cols=None):
    m = {"role": role, "content": content}
    if rows is not None:
        m["meta"] = {"envelope": {"data": {"rows": rows,
                                           "columns": cols or []}}}
    return m


ROWS = [{"city": "深圳", "n": 120}, {"city": "广州", "n": 88},
        {"city": "上海", "n": 64}]
COLS = ["city", "n"]


def convo(n, q="第%d个问题：某城市的订单与销售额统计", a="%d", pad=0):
    out = []
    for k in range(n):
        out.append(msg("user", q % k))
        out.append(msg("assistant", (a % k) + "数" * pad, ROWS, COLS))
    return out


class WindowShapeTest(unittest.TestCase):
    def test_short_convo_kept_whole(self):
        msgs = [msg("user", "每个城市有多少订单"),
                msg("assistant", "深圳 120，广州 88", ROWS, COLS)]
        h = ctx.build_history(msgs)
        self.assertEqual([x["role"] for x in h], ["user", "assistant"])
        self.assertIn("每个城市有多少订单", h[0]["content"])

    def test_starts_with_user(self):
        """不管怎么裁，窗口必须以 user 开头——否则模型看到半截回答。"""
        for n in (1, 3, 6, 10, 20):
            h = ctx.build_history(convo(n, pad=400))
            self.assertTrue(h, "n=%d 得到空窗口" % n)
            self.assertEqual(h[0]["role"], "user", "n=%d 首条不是 user" % n)

    def test_role_alternates(self):
        h = ctx.build_history(convo(8, pad=200))
        for i in range(1, len(h)):
            if h[i]["role"] == h[i - 1]["role"] == "assistant":
                self.fail("连续两条 assistant：%r" % [x["role"] for x in h])

    def test_budget_respected(self):
        h = ctx.build_history(convo(20, pad=600), budget=2000)
        total = sum(len(x["content"]) for x in h)
        # 至少装一轮，所以允许单轮超预算；多轮时不该大幅超出
        self.assertLessEqual(total, 2000 * 1.5, "窗口 %d 字符，预算 2000" % total)

    def test_turn_cap(self):
        h = ctx.build_history(convo(20), turns=3)
        # 3 轮 = 最多 3 条 user（+ 背景块 + assistant）
        n_user = sum(1 for x in h if x["role"] == "user")
        self.assertLessEqual(n_user, 4, "背景块 + 3 轮 user，实际 %d" % n_user)


class AnchorTest(unittest.TestCase):
    def test_anchor_survives_long_convo(self):
        """开场问题必须留在窗口里——它是整场对话的主题。"""
        msgs = [msg("user", "先看电商库的整体情况")] + convo(12, pad=400)
        h = ctx.build_history(msgs, budget=1500)
        text = "\n".join(x["content"] for x in h)
        self.assertIn("先看电商库的整体情况", text,
                      "开场问题被挤掉了，窗口里只剩最近几轮")

    def test_anchor_not_duplicated(self):
        """锚点在保留轮次里时不要再单独列一遍。"""
        msgs = [msg("user", "每个城市有多少订单"),
                msg("assistant", "ok", ROWS, COLS)]
        h = ctx.build_history(msgs)
        text = "\n".join(x["content"] for x in h)
        self.assertEqual(text.count("每个城市有多少订单"), 1)

    def test_pleasantry_not_anchor(self):
        msgs = [msg("user", "你好"), msg("assistant", "你好，要查什么？"),
                msg("user", "本月销售额"), msg("assistant", "9800", ROWS, COLS)]
        h = ctx.build_history(msgs)
        text = "\n".join(x["content"] for x in h)
        self.assertNotIn("开场问的是：「你好」", text)
        self.assertIn("本月销售额", text)

    def test_digest_lists_dropped_turns(self):
        """被挤出的轮次要出现在摘要里，不能无声消失。"""
        msgs = [msg("user", "第一个话题是订单量")] + convo(12, pad=500)
        h = ctx.build_history(msgs, budget=1200)
        text = "\n".join(x["content"] for x in h)
        self.assertTrue(("更早还问过" in text) or ("第一个话题是订单量" in text),
                        "被挤出窗口的早期话题既没摘要也没保留")


class DeepDataTest(unittest.TestCase):
    def test_recent_turns_carry_rows(self):
        """最近 2 轮要带真实数据行——追问「那广州呢」需要看到上一轮的数。"""
        msgs = [msg("user", "每个城市有多少订单"),
                msg("assistant", "深圳 120", ROWS, COLS),
                msg("user", "那广州呢"),
                msg("assistant", "广州 88", ROWS, COLS)]
        h = ctx.build_history(msgs)
        joined = "\n".join(x["content"] for x in h if x["role"] == "assistant")
        self.assertIn("当轮数据", joined)
        self.assertIn("深圳", joined)

    def test_old_turns_shape_only(self):
        """更早的轮次只留行数+列名，不塞数据行（省预算，也防复述旧数字）。"""
        msgs = convo(6, pad=50)
        h = ctx.build_history(msgs, turns=6, budget=900)
        ass = [x["content"] for x in h if x["role"] == "assistant"]
        self.assertTrue(any("当轮返回" in a for a in ass), "老轮次应只留形状")
        self.assertLessEqual(sum(1 for a in ass if "当轮数据" in a), 2,
                            "带数据行的轮次超过 2 个")

    def test_data_json_truncated(self):
        huge = [{"c%d" % i: "x" * 50} for i in range(60)]
        msgs = [msg("user", "查明细"), msg("assistant", "ok", huge, ["c0"])]
        h = ctx.build_history(msgs)
        self.assertLessEqual(len(h[-1]["content"]),
                             ctx.MSG_ASSIST_CHARS + ctx.DATA_CHARS + 60)


class WindowEntryTest(unittest.TestCase):
    def test_followup_gets_window_no_hint(self):
        w = ctx.build_window(convo(3), is_followup=True)
        self.assertTrue(w["history"])
        self.assertEqual(w["hint"], "")
        self.assertEqual(w["stats"]["mode"], "window")

    def test_independent_gets_hint_no_window(self):
        w = ctx.build_window(convo(3), is_followup=False)
        self.assertEqual(w["history"], [])
        self.assertTrue(w["hint"])
        self.assertEqual(w["stats"]["mode"], "hint")

    def test_empty_history(self):
        for f in (True, False):
            w = ctx.build_window([], is_followup=f)
            self.assertEqual(w["history"], [])
            self.assertEqual(w["hint"], "")

    def test_rewrite_followup_still_works(self):
        msgs = [msg("user", "每个城市有多少订单")]
        self.assertEqual(
            ctx.rewrite_followup("那广州呢", msgs),
            "那广州呢（承接上文：每个城市有多少订单）")

    def test_short_but_complete_question_not_rewritten(self):
        """「本月销售额」是完整问题，不能被拼上上一轮。

        2026-11-24 线上实证：上一轮「员工出差住宿标准是多少」+
        本轮「本月销售额」被拼成「员工出差住宿标准是多少，本月销售额」，
        模型据此调了 kb，还把旧问题填进参数，弹出错误的写确认卡片。
        串味的代价 >> 少补一点上下文。
        """
        msgs = [msg("user", "员工出差住宿标准是多少")]
        for q in ("本月销售额", "订单量", "销售额是多少"):
            self.assertEqual(ctx.rewrite_followup(q, msgs), q,
                             "%r 是完整问题，不该被改写" % q)

    def test_improve_elliptical_rewrite(self):
        """省略式改写：实测能把 nl2s 的 GROUP BY 从商品纠正到城市。"""
        msgs = [msg("user", "每个城市有多少订单")]
        self.assertEqual(ctx.rewrite_followup("按销售额排序", msgs),
                         "每个城市有多少订单，按销售额排序")
        self.assertEqual(ctx.rewrite_followup("换成上个月", msgs),
                         "每个城市有多少订单，换成上个月")

    def test_new_command_not_rewritten(self):
        """换话题的新指令不能被上文污染。

        实测反例：把「帮我看看售后」拼成
        「每个城市有多少订单，帮我看看售后」后，nl2s 完全忽略"售后"，
        答成纯城市订单统计。
        """
        msgs = [msg("user", "每个城市有多少订单")]
        for q in ("帮我看看售后", "再帮我查一下退款", "查一下上个月的销售额"):
            self.assertEqual(ctx.rewrite_followup(q, msgs), q, "%r 不该被改写" % q)

    def test_topic_switch_not_rewritten(self):
        msgs = [msg("user", "每个城市有多少订单")]
        for q in ("各城市的退款率", "客户在哪些城市", "看看各城市退款"):
            self.assertEqual(ctx.rewrite_followup(q, msgs), q, "%r 自带主语维度" % q)


class MessageReadDirectionTest(unittest.TestCase):
    """消息读取方向：多轮上下文要的是"刚刚聊了什么"。

    2026-11-24 修的 bug：`list_messages` 用 `ORDER BY id LIMIT ?` 取的是
    **最早** N 条。实测一个 46 条消息的会话，limit=20 拿到 id 477~496
    （会话开头），而用户正在问第 23 轮（id 522）——上下文一直在用会话开头
    当"上文"，这是"聊两句就接不上"的头号原因。
    """

    @classmethod
    def setUpClass(cls):
        import tempfile
        from platform_app.store import Store
        cls.tmp = tempfile.mkdtemp(prefix="msgdir_")
        cls.store = Store(os.path.join(cls.tmp, "t.db"))

    @classmethod
    def tearDownClass(cls):
        import shutil
        try:
            cls.store.close()
        except Exception:
            pass
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _session(self, n_turns):
        sid = self.store.create_session("t")
        for i in range(n_turns):
            self.store.add_message(sid, "user", "问题%d" % i)
            self.store.add_message(sid, "assistant", "回答%d" % i)
        return sid

    def test_recent_is_default(self):
        sid = self._session(30)                      # 60 条
        got = self.store.list_messages(sid, limit=10)
        self.assertEqual(len(got), 10)
        self.assertEqual(got[-1]["content"], "回答29",
                         "默认应取最近的，实际拿到的是 %r" % got[-1]["content"])
        self.assertEqual(got[0]["content"], "问题25")

    def test_recent_keeps_time_order(self):
        sid = self._session(5)
        got = self.store.list_messages(sid, limit=4)
        contents = [m["content"] for m in got]
        self.assertEqual(contents, ["问题3", "回答3", "问题4", "回答4"],
                         "最近 N 条也要按时间正序，调用方直接拼 prompt")

    def test_oldest_explicit(self):
        sid = self._session(30)
        got = self.store.list_messages(sid, limit=4, recent=False)
        self.assertEqual([m["content"] for m in got],
                         ["问题0", "回答0", "问题1", "回答1"])

    def test_full_when_limit_none(self):
        sid = self._session(30)
        self.assertEqual(len(self.store.list_messages(sid, limit=None)), 60)

    def test_first_messages_bypasses_limit(self):
        """锚点查询不受窗口 limit 影响——86 轮会话里第一句也得拿得到。"""
        sid = self._session(50)
        first = self.store.first_messages(sid, role="user", limit=3)
        self.assertEqual(first[0]["content"], "问题0")
        self.assertEqual(len(first), 3)

    def test_short_session_unaffected(self):
        sid = self._session(2)
        got = self.store.list_messages(sid, limit=200)
        self.assertEqual(len(got), 4)
        self.assertEqual(got[0]["content"], "问题0")


class AnchorParamTest(unittest.TestCase):
    """anchor 参数：长会话里第一句不在窗口内，靠独立查询补上。"""

    def test_anchor_used_when_outside_window(self):
        # 20 轮，预算只够装最近几轮
        msgs = convo(20, pad=300)
        h = ctx.build_history(msgs, budget=1000,
                              anchor="这条是大半轮之前问的开场问题")
        text = "\n".join(x["content"] for x in h)
        self.assertIn("这条是大半轮之前问的开场问题", text)

    def test_anchor_none_falls_back_to_first_turn(self):
        msgs = convo(20, pad=300)
        h = ctx.build_history(msgs, budget=1000)
        text = "\n".join(x["content"] for x in h)
        self.assertIn("第0个问题", text, "没传 anchor 时要退回用窗口里最早的")

    def test_anchor_only_no_messages(self):
        """只有锚点没有任何窗口消息时，也要给出背景块。"""
        h = ctx.build_history([], anchor="开场问题")
        self.assertEqual(len(h), 1)
        self.assertIn("开场问题", h[0]["content"])

    def test_empty_everything(self):
        self.assertEqual(ctx.build_history([], anchor=""), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
