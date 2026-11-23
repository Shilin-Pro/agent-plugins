# -*- coding: utf-8 -*-
"""dispatch：子进程隔离。崩溃/挂死/脏 stdout/坏 manifest 都只能变成 ok:false 信封。"""
import json
import os
import unittest
from unittest import mock

from . import helpers

dispatch = __import__("dispatch")
registry = __import__("registry")


def _by_dir(name, root=None):
    """按目录名找 record（坏掉的目录在 discover() 里是 "!dir" 键）。"""
    for rec in registry.discover(root or helpers.FAKES_ROOT).values():
        if rec.dir_name == name:
            return rec
    raise AssertionError("找不到假插件目录 %s" % name)


def _open(name, root=None):
    rec = _by_dir(name, root)
    if not rec.ok:
        raise unittest.SkipTest("%s 不可用: %s" % (name, rec.error))
    return rec


class TestDispatch(unittest.TestCase):
    def test_ok_envelope(self):
        env, info = dispatch.run(_open("fakesql"),
                                 {"db": "demo", "question": "每个维度的数量"})
        self.assertTrue(env["ok"], env)
        self.assertEqual(len(env["data"]["rows"]), 3)
        self.assertEqual(info["exit_code"], 0)
        self.assertEqual(info["source"], "subprocess")
        self.assertGreater(info["elapsed_ms"], 0)
        self.assertIn("orchestrator_proc_ms", env["meta"])

    def test_fail_envelope_passthrough(self):
        env, info = dispatch.run(_open("fakedb"), {"db": "nope", "question": "q"})
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "TABLE_NOT_FOUND")
        self.assertIn("把 db 改成 demo", env["error"]["hint"])
        self.assertEqual(info["exit_code"], 3)

    def test_plugin_crash_is_contained(self):
        env, info = dispatch.run(_open("fakecrash"), {"anything": "x"})
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "INTERNAL")
        self.assertIn("stdout 没有合法信封", env["error"]["message"])
        self.assertNotEqual(info["exit_code"], 0)
        # 崩溃细节留在 stderr，供排查，但不进信封 message 正文以外的地方
        self.assertIn("boom", info["stderr_tail"])

    def test_timeout_is_contained(self):
        env, info = dispatch.run(_open("fakehang"), {"seconds": 30}, timeout_s=1.5)
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "TIMEOUT")
        self.assertEqual(info["source"], "timeout")
        self.assertLess(info["elapsed_ms"], 10000)

    def test_loggy_stdout_still_parsed(self):
        env, info = dispatch.run(_open("fakeloggy"), {"k": "v"})
        self.assertTrue(env["ok"], env)
        self.assertEqual(env["data"]["rows"], [{"a": 1}])

    def test_missing_cli_is_synthetic(self):
        """半成品插件：有 manifest 但还没写 cli.py —— 不能抛，只能返回 INTERNAL 信封。"""
        import json as _json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "plugins")
            os.makedirs(os.path.join(root, "half"))
            with open(os.path.join(root, "half", "manifest.json"), "w",
                      encoding="utf-8") as f:
                _json.dump({"name": "half", "version": "0.0.1",
                            "summary": "半成品", "params": {}}, f)
            rec = [r for r in registry.discover(root).values()
                   if r.dir_name == "half"][0]
            env, info = dispatch.run(rec, {})
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "INTERNAL")
        self.assertEqual(info["source"], "synthetic")

    def test_bad_command_never_raises(self):
        """即使子进程根本起不来，dispatch 也只返回信封，不抛。"""
        import os
        old = os.environ.get("ORCH_PYTHON")
        os.environ["ORCH_PYTHON"] = "definitely-not-a-python"
        try:
            env, info = dispatch.run(_open("fakesql"), {"db": "demo", "question": "q"})
        finally:
            if old is None:
                os.environ.pop("ORCH_PYTHON", None)
            else:
                os.environ["ORCH_PYTHON"] = old
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "INTERNAL")

    def test_dry_run(self):
        env, info = dispatch.run(_open("fakesql"), {"db": "demo"}, dry_run=True)
        self.assertTrue(env["ok"])
        self.assertEqual(info["source"], "dry_run")
        self.assertIn("plugins.fakesql.cli", info["cmd"])

    def test_inproc_without_plugin_py(self):
        """没有 plugin.py 的插件不能进程内跑，必须给信封而不是抛异常。"""
        env, info = dispatch.run(_open("fakesql"), {"db": "demo"}, inproc=True)
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "INTERNAL")
        self.assertIn("plugin.py", env["error"]["message"])
        self.assertEqual(info["source"], "inproc")

    def test_describe_matches_manifest(self):
        m, info = dispatch.describe(_open("fakesql"))
        self.assertIsNotNone(m, info)
        self.assertEqual(m["name"], "fakesql")

    def test_inproc_timeout_releases_slot_and_bounds_zombies(self):
        """超时不能让卡死线程永久占满 inproc 槽位。

        旧行为：8 次慢插件后进程内模式永久 BUSY。
        新行为：超时归还槽位，但 zombie 达到上限后拒绝继续建线程；
        卡死线程最终结束时 zombie 归零。
        """
        import importlib
        import tempfile
        import threading
        import time
        import types

        release = threading.Event()
        self.addCleanup(release.set)

        def fake_run(params, ctx):
            release.wait(5)
            return {"ok": True, "data": {"rows": []}, "meta": {}}

        fake_mod = types.SimpleNamespace(run=fake_run)
        tmp = tempfile.mkdtemp(prefix="inproc_hang_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        pdir = os.path.join(tmp, "plugins", "hang")
        os.makedirs(pdir)
        with open(os.path.join(pdir, "plugin.py"), "w", encoding="utf-8") as f:
            f.write("# fake plugin\n")
        rec = types.SimpleNamespace(name="hang", dir_name="hang", dir=pdir)

        sem = threading.BoundedSemaphore(1)
        with mock.patch.object(dispatch, "_INPROC_SEM", sem), \
                mock.patch.object(dispatch, "_INPROC_ZOMBIES", 0), \
                mock.patch.object(dispatch, "_INPROC_ZOMBIE_MAX", 1), \
                mock.patch.object(importlib, "import_module",
                                  return_value=fake_mod):
            env, info = dispatch.run(rec, {}, timeout_s=1, inproc=True,
                                     plugins_root=tmp)
            self.assertEqual(env["error"]["code"], "TIMEOUT")
            self.assertEqual(info["source"], "timeout")
            self.assertEqual(dispatch.inproc_stats()["zombies"], 1)

            # 槽位已归还，但 zombie 到上限：立刻 BUSY，不再新建线程
            env2, info2 = dispatch.run(rec, {}, timeout_s=1, inproc=True,
                                       plugins_root=tmp)
            self.assertEqual(env2["error"]["code"], "BUSY")
            self.assertEqual(info2["source"], "busy")

            release.set()
            deadline = time.time() + 5
            while dispatch.inproc_stats()["zombies"] and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(dispatch.inproc_stats()["zombies"], 0)


if __name__ == "__main__":
    unittest.main()
