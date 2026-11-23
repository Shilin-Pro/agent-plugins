# -*- coding: utf-8 -*-
"""库级 RBAC：配置解析 + 三个旁路入口共用的判定。

此前 ROLE_DBS 全是 None，can_use_db() 永远 True——这层权限是空实现。
本测试钉住：配置能收紧、默认不误伤、显式禁止与不限能区分。
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from platform_app import rbac  # noqa: E402


class RoleDbsTest(unittest.TestCase):
    def test_parse_simple_and_json(self):
        simple = rbac._parse_role_dbs(
            "boss=*;analyst=excel_import,demo;cs=none")
        self.assertIsNone(simple["boss"])
        self.assertEqual(simple["analyst"], ["excel_import", "demo"])
        self.assertEqual(simple["cs"], [])

        js = rbac._parse_role_dbs(
            '{"boss": null, "analyst": ["excel_import"], "ops": []}')
        self.assertIsNone(js["boss"])
        self.assertEqual(js["analyst"], ["excel_import"])
        self.assertEqual(js["ops"], [])

    def test_env_is_loaded_without_breaking_defaults(self):
        with mock.patch.dict(os.environ,
                             {"PLATFORM_ROLE_DBS": "cs=excel_import"}, clear=False):
            merged = rbac._load_role_dbs()
        self.assertEqual(merged["cs"], ["excel_import"])
        # 未配置的角色仍保持原来的 None（不误伤老部署）
        self.assertIsNone(merged["boss"])

    def test_can_use_db_respects_configured_scope(self):
        with mock.patch.dict(rbac.ROLE_DBS,
                             {"cs": ["excel_import"],
                              "analyst": [],
                              "boss": None}, clear=False):
            self.assertTrue(rbac.can_use_db("cs", "excel_import"))
            self.assertFalse(rbac.can_use_db("cs", "other_db"))
            self.assertFalse(rbac.can_use_db("analyst", "excel_import"))
            self.assertTrue(rbac.can_use_db("boss", "whatever"))

    def test_allowed_dbs_returns_copy(self):
        with mock.patch.dict(rbac.ROLE_DBS, {"cs": ["excel_import"]}, clear=False):
            got = rbac.allowed_dbs("cs")
            got.append("hacked")
            self.assertEqual(rbac.allowed_dbs("cs"), ["excel_import"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
