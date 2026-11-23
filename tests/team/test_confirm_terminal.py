# -*- coding: utf-8 -*-
"""写操作确认：**数据库写成功了，就不能显示失败**。

用户故事（2026-11-23 审计，实测可复现）
--------------------------------------
老板点「确认发货」，dml 真的把订单改成已发货了；但紧接着平台在生成
确认文案时抛了异常（例如 e2s 的 rows 是 "1,2xx" 这种字符串、或
add_message 碰到 sqlite busy），被最外层 except 接住，于是：

    卡片显示「执行失败」+ 数据库里货已经发了

用户看到失败会重新发起一次 —— 这就是**重复写**。而重复写一条已经
发出的货，比少写一条危险得多。所以这里锁死三条不变式：

  1. 业务 ok=True 时，终态必须是 SUCCEEDED，与排版是否成功无关；
  2. 排版/记账失败只能记日志，不能改变返回的 ok；
  3. 排版崩了也要给人一句能看懂的话（不能返回空串或"失败"）。
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from tests.team.helpers import env


class ConfirmTerminalStateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import server, store as storemod
        cls.server = server
        cls.tmp = tempfile.mkdtemp(prefix="team_confirm_terminal_")
        cls._env = env(KB_DB_PATH=os.path.join(cls.tmp, "kb.sqlite"),
                       PLATFORM_DEFAULT_PASSWORD="TeamAcceptance!2026")
        cls._env.__enter__()
        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {"STORE": server.STORE, "GATE": server.GATE}
        server.STORE = cls.store
        # 用生产同款配置：Gate 带 Store，终态落在 confirm_task 表里。
        # 内存模式测不出"重启后卡片还在"这条真实约束。
        server.GATE = server.gatemod.Gate(cls.store)
        cls.sid = cls.store.create_session("team-confirm-state", user_id="u_boss")

    @classmethod
    def tearDownClass(cls):
        cls.server.STORE = cls._orig["STORE"]
        cls.server.GATE = cls._orig["GATE"]
        cls.store.close()
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _pending(self, plugin="dml", params=None):
        return self.server.GATE.put(
            self.sid, plugin, "把订单3001发货",
            params or {"db": "", "task": "order_ship",
                       "params": {"order_id": 3001, "to_status": "shipped",
                                  "expect_status": "paid"}},
            preview=None, operator="u_boss")

    def test_write_success_survives_answer_build_crash(self):
        """排版函数整个炸掉，终态仍必须是 SUCCEEDED。"""
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        p = self._pending()
        fake_env = {"ok": True, "data": {"task": "order_ship", "affected": 1,
                                         "table": "04_fact_order"},
                    "meta": {"elapsed_ms": 9}}
        with mock.patch.object(self.server.odispatch, "run",
                               return_value=(fake_env, {"mode": "inproc"})), \
                mock.patch.object(self.server, "_confirm_answer",
                                  side_effect=RuntimeError("boom")):
            out = self.server.do_confirm(p["id"], user=user)

        self.assertTrue(out.get("ok"), "业务成功时不能返回失败：%r" % (out,))
        task = self.store.get_confirm(p["id"])
        self.assertEqual(task.get("status"), "SUCCEEDED",
                         "终态被排版异常改写了：%r" % (task,))
        # 兜底话术必须说清"已经执行了"，不能让用户以为没执行
        answer = out.get("answer") or ""
        self.assertIn("已执行", answer, answer)
        self.assertNotIn("失败", answer, answer)

    def test_write_success_survives_record_crash(self):
        """记账（消息/审计/用量）失败，同样不许改写终态。"""
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        p = self._pending()
        fake_env = {"ok": True, "data": {"task": "order_ship", "affected": 1},
                    "meta": {}}
        with mock.patch.object(self.server.odispatch, "run",
                               return_value=(fake_env, {"mode": "inproc"})), \
                mock.patch.object(self.server.STORE, "add_message",
                                  side_effect=RuntimeError("database is locked")):
            out = self.server.do_confirm(p["id"], user=user)

        self.assertTrue(out.get("ok"), out)
        task = self.store.get_confirm(p["id"])
        self.assertEqual(task.get("status"), "SUCCEEDED")

    def test_e2s_rows_with_thousands_separator_does_not_crash(self):
        """e2s 的 rows 可能是 "1,2xx" 这种字符串，裸 int() 会炸。

        这是真实触发路径：它不该让一次成功的导入显示成失败。
        """
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        p = self.server.GATE.put(
            self.sid, "e2s", "把表格导入 excel_import",
            {"mode": "import", "path": "data/uploads/x.xlsx", "db": "excel_import"},
            preview=None, operator="u_boss")
        fake_env = {"ok": True, "data": {
            "db": "excel_import",
            "tables": [{"table": "t1", "rows": "1,200"},
                       {"table": "t2", "rows": 30}],
            "failed_files": [],
        }, "meta": {}}
        with mock.patch.object(self.server.odispatch, "run",
                               return_value=(fake_env, {"mode": "inproc"})):
            out = self.server.do_confirm(p["id"], user=user)

        self.assertTrue(out.get("ok"), out)
        self.assertIn("1230", (out.get("answer") or "").replace(",", ""))

    def test_real_failure_still_reports_failure(self):
        """反向断言：业务真的失败时，不能被上面的容错改成成功。"""
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        p = self._pending()
        fake_env = {"ok": False,
                    "error": {"code": "AFFECTED_MISMATCH", "message": "影响 0 行",
                              "hint": "可能已被别人改过"}}
        with mock.patch.object(self.server.odispatch, "run",
                               return_value=(fake_env, {"mode": "inproc"})):
            out = self.server.do_confirm(p["id"], user=user)

        self.assertFalse(out.get("ok"), out)
        task = self.store.get_confirm(p["id"])
        self.assertEqual(task.get("status"), "FAILED")
        self.assertIn("失败", out.get("answer") or "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
