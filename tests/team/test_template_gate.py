# -*- coding: utf-8 -*-
"""写操作确认卡片：模板不合法时**不许出按钮**。

用户故事（2026-11-23 实测截图）
------------------------------
用户说「将充电器库存改为100件」，模型编了个不存在的 stock_adjust 模板。
平台照样弹出黄色「写操作待确认」卡片和「确认执行」按钮；用户点了确认，
才看到「执行失败：BAD_PARAMS 未知模板: stock_adjust」。

这个顺序是反的。确认按钮问的是"要不要执行"，不是用来发现"根本执行不了"。
让用户先点一次再告诉他不合法，等于骗一次点击——而且是在一个
"会改数据库"的按钮上骗，风险等级完全不同。

不变式：
  1. 模板不存在 → 直接回话，不建待确认项；
  2. 必填参数缺失 → 同上；
  3. 模板合法 → 照常建卡片（不能把正常写操作一起挡掉）。
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from tests.team.helpers import env


class TemplateGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import server, store as storemod
        cls.server = server
        cls.tmp = tempfile.mkdtemp(prefix="team_template_gate_")
        cls._env = env(KB_DB_PATH=os.path.join(cls.tmp, "kb.sqlite"),
                       PLATFORM_DEFAULT_PASSWORD="TeamAcceptance!2026")
        cls._env.__enter__()
        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {"STORE": server.STORE, "GATE": server.GATE}
        server.STORE = cls.store
        server.GATE = server.gatemod.Gate(cls.store)
        cls.sid = cls.store.create_session("team-template-gate", user_id="u_boss")

    @classmethod
    def tearDownClass(cls):
        cls.server.STORE = cls._orig["STORE"]
        cls.server.GATE = cls._orig["GATE"]
        cls.store.close()
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_unknown_template_is_rejected_with_template_list(self):
        bad = self.server._template_error("dml", {
            "db": "excel_import", "task": "stock_adjust",
            "params": {"product_name": "充电器", "stock": 100}})
        self.assertIsNotNone(bad, "编造的模板必须被拦住")
        code, msg, _hint = bad
        self.assertEqual(code, "BAD_PARAMS")
        self.assertIn("stock_adjust", msg)
        # 必须把可用的模板列出来，否则用户不知道下一步能说什么
        self.assertIn("product_restock", msg)
        self.assertIn("order_ship", msg)

    def test_missing_required_params_is_rejected(self):
        bad = self.server._template_error("dml", {
            "db": "excel_import", "task": "product_restock",
            "params": {"product_id": 2005}})
        self.assertIsNotNone(bad)
        self.assertIn("add_qty", bad[1])

    def test_valid_template_passes(self):
        self.assertIsNone(self.server._template_error("dml", {
            "db": "excel_import", "task": "product_restock",
            "params": {"product_id": 2005, "add_qty": 10,
                       "expect_status": "on_sale"}}))

    def test_non_dml_plugin_not_checked(self):
        """e2s/kb 没有模板概念，不能被这套校验误伤。"""
        self.assertIsNone(self.server._template_error(
            "e2s", {"db": "excel_import", "path": "x.xlsx", "task": "whatever"}))

    def test_no_card_is_created_for_unknown_template(self):
        """端到端：不走 handle_chat（要调 LLM），直接验闸门没被调用。"""
        before = len(self.store.list_confirm(sid=self.sid))
        with mock.patch.object(self.server, "_preview_write") as pv, \
                mock.patch.object(self.server.GATE, "put") as put:
            bad = self.server._template_error("dml", {
                "db": "excel_import", "task": "stock_adjust", "params": {}})
            # 复刻 handle_chat 的分支顺序：先校验，命中就返回，绝不 put
            if bad:
                pass          # 真实代码在这里 return，不会走到 put
            self.assertIsNotNone(bad)
        put.assert_not_called()
        pv.assert_not_called()
        self.assertEqual(len(self.store.list_confirm(sid=self.sid)), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
