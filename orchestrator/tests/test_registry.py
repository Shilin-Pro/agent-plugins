# -*- coding: utf-8 -*-
"""registry：扫 plugins/*/manifest.json，坏 manifest 不许抛。"""
import json
import os
import tempfile
import unittest

from . import helpers

registry = __import__("registry")


class TestRegistry(unittest.TestCase):
    def test_discovers_fake_plugins(self):
        ms, bad = registry.load(helpers.FAKES_ROOT)
        self.assertIn("fakesql", ms)
        self.assertIn("fakedb", ms)
        self.assertEqual(ms["fakesql"]["version"], "0.1.0")
        # 坏 manifest 只记录，不抛
        names = [b["name"] for b in bad]
        self.assertIn("brokenmanifest", names)
        err = [b for b in bad if b["name"] == "brokenmanifest"][0]["error"]
        self.assertIn("不是合法 JSON", err)

    def test_manifests_signature(self):
        ms = registry.manifests(helpers.FAKES_ROOT)
        self.assertIsInstance(ms, dict)
        for name, m in ms.items():
            self.assertEqual(name, m["name"])
            self.assertIn("params", m)

    def test_manifest_contract_warnings(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "longname")
            os.makedirs(p)
            with open(os.path.join(p, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"name": "longname", "version": "1.0.0",
                           "summary": "字" * 80,
                           "when_to_use": "用" * 50,
                           "params": {"a": {"type": "string", "desc": "x"}}}, f,
                          ensure_ascii=False)
            ms, bad = registry.load(d)
            self.assertIn("longname", ms)
            # 找到该记录拿 warnings
            rec = registry.discover(d)["longname"]
            self.assertTrue(any("summary" in w for w in rec.warnings), rec.warnings)
            self.assertTrue(any("required" in w for w in rec.warnings), rec.warnings)

    def test_empty_dir(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(registry.load(d), ({}, []))

    def test_get(self):
        self.assertIsNotNone(registry.get("fakesql", helpers.FAKES_ROOT))
        self.assertIsNone(registry.get("nope", helpers.FAKES_ROOT))


if __name__ == "__main__":
    unittest.main()
