# -*- coding: utf-8 -*-
"""会话标题回归：默认用首条用户查询内容，不再停在"新会话"。

写入点在 Store.add_message（所有聊天入口的公共落盘处），列表侧对升级前的
老数据做一次展示回退，不需要迁移脚本刷库。锁住这几个边界：
  1. 首条用户消息写入时替换占位标题；后续消息不再改；
  2. 显式指定的标题不能被覆盖；
  3. 多行/超长文本压成一行并截断；
  4. 只有 user 消息触发，assistant 不触发；
  5. 历史占位标题在 list_sessions 里回退到首条查询。
"""
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from platform_app import store as storemod  # noqa: E402


class SessionTitleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="session_title_")
        self.store = storemod.Store(os.path.join(self.tmp, "p.db"))

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _title(self, sid):
        return self.store.get_session(sid)["title"]

    def test_first_user_message_becomes_title(self):
        sid = self.store.create_session(user_id="u_boss")
        self.assertEqual(self._title(sid), "新会话")
        self.store.add_message(sid, "user", "厦门有多少订单")
        self.assertEqual(self._title(sid), "厦门有多少订单")
        self.store.add_message(sid, "assistant", "4 笔")
        self.store.add_message(sid, "user", "再来一次")
        self.assertEqual(self._title(sid), "厦门有多少订单")

    def test_explicit_title_is_never_overwritten(self):
        sid = self.store.create_session("月度复盘", user_id="u_boss")
        self.store.add_message(sid, "user", "厦门有多少订单")
        self.assertEqual(self._title(sid), "月度复盘")

    def test_text_is_flattened_and_truncated(self):
        sid = self.store.create_session(user_id="u_boss")
        self.store.add_message(sid, "user", "  厦门\n 有多少  订单\t呢  ")
        self.assertEqual(self._title(sid), "厦门 有多少 订单 呢")

        sid2 = self.store.create_session(user_id="u_boss")
        self.store.add_message(sid2, "user", "长" * 100)
        self.assertEqual(len(self._title(sid2)), storemod.SESSION_TITLE_MAX + 1)
        self.assertTrue(self._title(sid2).endswith("…"))

    def test_assistant_only_does_not_name_session(self):
        sid = self.store.create_session(user_id="u_boss")
        self.store.add_message(sid, "assistant", "演示答案")
        self.assertEqual(self._title(sid), "新会话")

    def test_empty_user_text_does_not_name_session(self):
        sid = self.store.create_session(user_id="u_boss")
        self.store.add_message(sid, "user", "   \n  ")
        self.assertEqual(self._title(sid), "新会话")

    def test_list_sessions_backfills_legacy_placeholder(self):
        sid = self.store.create_session(user_id="u_boss")
        # 模拟升级前的数据：标题是占位符，但已有用户消息
        self.store.add_message(sid, "assistant", "旧答案")
        self.store.add_message(sid, "user", "旧会话的首条查询")
        # 手动退回占位标题，模拟升级前落库的数据
        self.store.rename_session(sid, "新会话")
        rows = self.store.list_sessions(user_id="u_boss")
        self.assertEqual(rows[0]["title"], "旧会话的首条查询")
        # 内部拼接字段不能泄漏到 API 响应
        self.assertNotIn("first_q", rows[0])

    def test_list_sessions_keeps_named_session(self):
        sid = self.store.create_session("我自己起的名", user_id="u_boss")
        self.store.add_message(sid, "user", "首条查询")
        rows = self.store.list_sessions(user_id="u_boss")
        self.assertEqual(rows[0]["title"], "我自己起的名")

if __name__ == "__main__":
    unittest.main(verbosity=2)
