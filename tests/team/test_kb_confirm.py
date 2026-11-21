# -*- coding: utf-8 -*-
"""写操作确认卡片：kb 导入的结果必须说人话。

用户故事：老板确认「把这批制度文档导入知识库」，确认后的回复应说明
导入了几个文档、几个分块；不能显示「影响 None 行」这种 dml 口径。
"""
import os
import shutil
import tempfile
import unittest
from unittest import mock

from tests.team.helpers import env


class KbConfirmTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import server, store as storemod
        cls.server = server
        cls.tmp = tempfile.mkdtemp(prefix="team_kb_confirm_")
        cls._env = env(KB_DB_PATH=os.path.join(cls.tmp, "kb.sqlite"),
                       PLATFORM_DEFAULT_PASSWORD="TeamAcceptance!2026")
        cls._env.__enter__()
        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {"STORE": server.STORE, "GATE": server.GATE}
        server.STORE = cls.store
        server.GATE = server.gatemod.Gate()
        cls.sid = cls.store.create_session("team-confirm", user_id="u_boss")

    @classmethod
    def tearDownClass(cls):
        cls.server.STORE = cls._orig["STORE"]
        cls.server.GATE = cls._orig["GATE"]
        cls.store.close()
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_kb_ingest_confirmation_reports_docs_and_chunks(self):
        user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}
        p = self.server.GATE.put(
            self.sid, "kb", "把这批制度文档导入知识库",
            {"mode": "ingest", "path": "data/uploads/员工差旅报销制度.md"},
            preview=None, operator="u_boss")
        fake_env = {"ok": True, "data": {
            "files": 1, "docs": 1, "chunks": 3, "skipped": 0,
            "detail": [{"doc": "员工差旅报销制度", "chunks": 3}],
        }, "meta": {"elapsed_ms": 12}}
        with mock.patch.object(self.server.odispatch, "run",
                               return_value=(fake_env, {"mode": "inproc"})):
            out = self.server.do_confirm(p["id"], user=user)
        self.assertTrue(out.get("ok"), out)
        answer = out.get("answer") or ""
        self.assertIn("文档", answer, answer)
        self.assertIn("3", answer, answer)
        self.assertNotIn("None", answer, answer)      # 修复前：「影响 None 行」
        self.assertNotIn("affected", answer, answer)


if __name__ == "__main__":
    unittest.main(verbosity=2)
