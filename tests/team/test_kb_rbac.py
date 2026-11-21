# -*- coding: utf-8 -*-
"""知识库权限与直通路由的独立验收。

产品规则（来自 README/manifest）：
  - kb 是只读检索能力，四类角色都能在对话里问制度文档；
  - 权限系统必须对「直通快路径」同样生效，不能因为绕过 LLM 就绕过 RBAC；
  - 知识库为空时应自然回退，不是报错。
"""
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from tests.team.helpers import env, seed_kb

QUESTION = "员工出差住宿标准是多少？"


class KbPermissionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import qcache, server, store as storemod
        cls.server = server
        cls.tmp = tempfile.mkdtemp(prefix="team_kb_")
        cls.kb_path = os.path.join(cls.tmp, "kb.sqlite")
        cls._env = env(KB_DB_PATH=cls.kb_path,
                       PLATFORM_DEFAULT_PASSWORD="TeamAcceptance!2026")
        cls._env.__enter__()
        seed_kb(cls.kb_path)

        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig_store = server.STORE
        cls._orig_cache = server.CACHE
        server.STORE = cls.store
        server.CACHE = qcache.QueryCache(cls.store)
        cls.sid = cls.store.create_session("team-kb", user_id="u_boss")

    @classmethod
    def tearDownClass(cls):
        cls.server.STORE = cls._orig_store
        cls.server.CACHE = cls._orig_cache
        cls.store.close()
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _user(self, role):
        return {"id": "u_" + role, "name": role, "dept": "team", "role": role}

    def test_kb_registered_for_all_chat_roles(self):
        for role in ("boss", "analyst", "cs", "ops"):
            self.assertIn("kb", self.server.rbacmod.allowed_plugins(role),
                          "角色 %s 的插件清单缺少 kb" % role)

    def test_direct_path_honours_plugin_permission(self):
        # 临时收紧 cs：直通路径必须和正常调度一样拒绝
        with mock.patch.dict(self.server.rbacmod.ROLE_PLUGINS,
                             {"cs": ["nl2s"]}, clear=False):
            denied = self.server._try_kb_direct(
                self.sid, QUESTION, self._user("cs"), time.time())
            self.assertIsNone(denied)
            allowed = self.server._try_kb_direct(
                self.sid, QUESTION, self._user("boss"), time.time())
            self.assertIsNotNone(allowed)
            self.assertIn("500", allowed.get("answer") or "")

    def test_empty_kb_falls_through(self):
        empty = os.path.join(self.tmp, "empty_kb.sqlite")
        with env(KB_DB_PATH=empty):
            out = self.server._try_kb_direct(
                self.sid, QUESTION, self._user("boss"), time.time())
            self.assertIsNone(out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
