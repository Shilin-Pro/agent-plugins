# -*- coding: utf-8 -*-
"""契约一致性回归（2026-11-21 契约审查后新增）。

锁住四件事，防止再退化：
  1. 4 个插件的 CLI 在任何错误参数下都输出「一行合法 JSON 信封 + 退出码 2/3」，
     不许 traceback + exit 1（契约 §5）。
  2. tools 预算按插件数缩放，且选中档位的 description 不能全空（契约 §8）。
  3. manifest 不超契约 §2 的长度上限。
  4. known_dbs() 纯文件实现，不依赖 `plugins.nl2s` 可 import（契约 §4 分层）。

全部离线：不连库、不调 LLM、不改真实数据。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from orchestrator import main as orch_main          # noqa: E402
from orchestrator import registry, router           # noqa: E402

PLUGIN_NAMES = ("dml", "e2s", "kb", "nl2s")
LIMITS = {"summary": 60, "when_to_use": 40, "when_not_to_use": 40}


def _run_cli(args, stdin_text=""):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    p = subprocess.run([sys.executable] + args, cwd=ROOT,
                       input=(stdin_text or "").encode("utf-8"),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=120, env=env)
    out = p.stdout.decode("utf-8", "replace")
    return p.returncode, out, p.stderr.decode("utf-8", "replace")


class TestCliContract(unittest.TestCase):
    """契约 §5：stdout 一行 JSON；错误退出码 2/3。"""

    def _assert_one_envelope(self, out, where):
        lines = [l for l in out.splitlines() if l.strip()]
        self.assertEqual(len(lines), 1, "%s: stdout 应只有一行 JSON，实际 %d 行: %r"
                         % (where, len(lines), out[:300]))
        obj = json.loads(lines[0])
        self.assertIn("ok", obj, "%s: 信封缺 ok" % where)
        meta = obj.get("meta") or {}
        for k in ("elapsed_ms", "plugin", "version"):
            self.assertIn(k, meta, "%s: 信封 meta 缺 %s: %r" % (where, k, meta))
        return obj

    def test_describe_all_plugins(self):
        for name in PLUGIN_NAMES:
            rc, out, err = _run_cli(["-m", "plugins.%s.cli" % name, "describe"])
            self.assertEqual(rc, 0, "%s describe 失败: %s" % (name, err[-500:]))
            lines = [l for l in out.splitlines() if l.strip()]
            self.assertEqual(len(lines), 1, "%s describe stdout 应只有一行 JSON" % name)
            obj = json.loads(lines[0])
            self.assertEqual(obj.get("name"), name)
            self.assertIn("params", obj)

    def test_bad_params_are_envelopes_not_tracebacks(self):
        cases = [
            ("缺 --params 值", ["-m", "plugins.kb.cli", "run", "--params"], ""),
            ("坏 JSON", ["-m", "plugins.kb.cli", "run", "--params", "{bad"], ""),
            ("参数是数组", ["-m", "plugins.kb.cli", "run", "--params", "[]"], ""),
            ("参数文件不存在", ["-m", "plugins.kb.cli", "run",
                                "--params-file", "Z:/no_such_file.json"], ""),
            ("空 stdin", ["-m", "plugins.kb.cli", "run", "--stdin"], ""),
            ("未知命令", ["-m", "plugins.kb.cli", "frobnicate"], ""),
        ]
        for label, args, stdin_text in cases:
            rc, out, err = _run_cli(args, stdin_text)
            self.assertIn(rc, (2, 3), "%s: 退出码应为 2/3，实际 %s\nstderr=%s"
                          % (label, rc, err[-400:]))
            obj = self._assert_one_envelope(out, label)
            self.assertFalse(obj.get("ok"), "%s: 应返回失败信封" % label)
            self.assertNotIn("Traceback", err, "%s: 不应打 traceback" % label)


class TestToolsBudget(unittest.TestCase):
    """契约 §8：预算按插件数缩放，且描述不能全空。"""

    def test_real_manifests_within_budget_and_have_description(self):
        manifests, problems = registry.load()
        self.assertEqual(sorted(manifests), list(PLUGIN_NAMES))
        self.assertEqual(problems, [])
        tools, info = router.build_tools(manifests)
        self.assertTrue(info["within_budget"], info)
        self.assertLessEqual(info["est_tokens"], info["budget"])
        self.assertEqual(info["budget"], router.token_budget(len(manifests)))
        descs = [(t["function"]["name"], t["function"]["description"]) for t in tools]
        self.assertTrue(all(d for _, d in descs),
                        "tools description 不能全空（否则模型只能按名字猜）: %r" % descs)

    def test_budget_scales_with_plugin_count(self):
        self.assertEqual(router.token_budget(2), 300)
        self.assertEqual(router.token_budget(4), 420)
        self.assertEqual(router.token_budget(6), 540)
        self.assertEqual(router.token_budget(1), 300)

    def test_manifest_limits(self):
        manifests, _ = registry.load()
        for name, m in manifests.items():
            for field, limit in LIMITS.items():
                v = m.get(field) or ""
                self.assertLessEqual(len(v), limit,
                                     "%s.%s 长度 %d 超契约上限 %d"
                                     % (name, field, len(v), limit))


class TestLayering(unittest.TestCase):
    """契约 §4：编排层不读插件源码。"""

    def test_nl2s_request_path_does_not_import_kb_internals(self):
        """nl2s 的请求路径只能依赖 pluginlib，不能 import kb 的私有模块。

        2026-11-23：阶段 b0b 直接 `from plugins.kb.kbcore.kbstore import KBStore`，
        kb 目录一改名/重构，nl2s 就先崩。现在统一走 pluginlib.SchemaStore。
        """
        p = os.path.join(ROOT, "plugins", "nl2s", "plugin.py")
        with open(p, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("from plugins.kb", src)
        self.assertNotIn("import plugins.kb", src)

    def test_known_dbs_works_without_nl2s_import(self):
        with mock.patch.dict(sys.modules, {"plugins.nl2s": None,
                                           "plugins.nl2s.metrics": None}):
            dbs = orch_main.known_dbs()
        self.assertIn("excel_import", dbs)
        self.assertNotIn("_template", dbs)

    def test_scan_plugins_surfaces_manifest_warnings(self):
        with tempfile.TemporaryDirectory(prefix="contract_warn_") as tmp:
            pdir = os.path.join(tmp, "toobig")
            os.makedirs(pdir)
            manifest = {"name": "toobig", "version": "1.0.0",
                        "summary": "x" * 80,
                        "params": {"q": {"type": "string", "required": True,
                                         "desc": "q"}}}
            with open(os.path.join(pdir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False)
            manifests, problems, warnings = orch_main._scan_plugins(tmp)
            self.assertIn("toobig", manifests)
            self.assertTrue(any(w["name"] == "toobig" for w in warnings),
                            "manifest 长度告警必须暴露: %r" % warnings)


if __name__ == "__main__":
    unittest.main(verbosity=2)
