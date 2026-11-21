# -*- coding: utf-8 -*-
"""e2s 安全回归：ctx.dry_run=True 必须完全不写库（审计 P0 #2）。

修复前：ctx.dry_run=True 只跳过 catalog，仍然 ensure_database + DROP TABLE
+ 建表 + 灌数，调用方以为在「预演」，实际删表重建。

本用例把 Excel2MySQL core 的写库函数替换成记录器（monkeypatch，不落盘），
断言 dry_run 路径 0 调用；同时断言返回结构与 mode=inspect 一致。
全程不连 MySQL、不调 LLM。

跑法：
    python -m plugins.e2s.tests.test_e2s_safety
"""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))          # plugins/e2s/tests
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(_HERE)))                # agent-plugins/
sys.path.insert(0, ROOT)

from plugins.e2s import plugin as e2s  # noqa: E402

# 任何一条被调用都说明 dry_run 路径碰了数据库。
WRITE_FUNCS = ("make_engine", "ensure_database", "drop_and_create",
               "coerce_for_mysql", "insert_data")


def _write_csv(dirpath):
    path = os.path.join(dirpath, "dry_run_probe.csv")
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        f.write("order_id,customer,amount\n1,张三,100\n2,李四,200\n")
    return path


class E2sDryRunSafetyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.core = e2s._paths.load_core()
        except ImportError as e:  # 缺 excel2mysql 时跳过，不伪装成通过
            raise unittest.SkipTest("excel2mysql 不可用: %s" % e)
        cls.tmp = tempfile.mkdtemp(prefix="e2s_dry_")
        cls.csv = _write_csv(cls.tmp)
        cls._old_roots = os.environ.get("E2S_ALLOWED_ROOTS")
        os.environ["E2S_ALLOWED_ROOTS"] = cls.tmp

    @classmethod
    def tearDownClass(cls):
        if cls._old_roots is None:
            os.environ.pop("E2S_ALLOWED_ROOTS", None)
        else:
            os.environ["E2S_ALLOWED_ROOTS"] = cls._old_roots
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _run_recording(self, params, ctx):
        """跑一次 e2s，返回 (结果信封, 写库调用记录)。"""
        writes = []

        def recorder(name):
            def _f(*args, **kwargs):
                writes.append(name)
                return None
            return _f

        patchers = [mock.patch.object(self.core, name, recorder(name))
                    for name in WRITE_FUNCS]
        patchers.append(mock.patch.object(e2s.cat, "generate",
                                         recorder("catalog.generate")))
        # 禁止任何真实 LLM 调用：导入路径默认 use_llm="auto"，这里强制规则推断。
        # （reverse 用例会走 import 路径，不挡的话可能真的发出 LLM 请求。）
        patchers.append(mock.patch.object(self.core, "llm_available", lambda: False))
        patchers.append(mock.patch.object(self.core, "clear_llm_cache", lambda: None))
        for p in patchers:
            p.start()
        try:
            result = e2s.run(params, ctx)
        finally:
            for p in reversed(patchers):
                p.stop()
        return result, writes

    def _params(self, **over):
        p = {"mode": "import", "db": "e2s_dry_run_probe", "path": self.csv}
        p.update(over)
        return p

    def test_dry_run_import_writes_nothing(self):
        r, writes = self._run_recording(self._params(), {"dry_run": True})
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(writes, [], "dry_run 仍在写库，调用链：%r" % (writes,))
        self.assertFalse(r["data"].get("wrote_db"), r["data"])
        self.assertEqual(r["data"].get("mode"), "inspect", r["data"])

    def test_dry_run_result_matches_inspect(self):
        dry, dry_writes = self._run_recording(self._params(), {"dry_run": True})
        ins, ins_writes = self._run_recording(self._params(mode="inspect"), {})
        self.assertTrue(dry.get("ok"), dry)
        self.assertTrue(ins.get("ok"), ins)
        self.assertEqual(dry_writes, [])
        self.assertEqual(ins_writes, [])
        for key in ("mode", "wrote_db", "db", "files", "failed_files"):
            self.assertEqual(dry["data"].get(key), ins["data"].get(key), key)
        self.assertEqual(
            [(t["name"], t["rows"], t["cols"]) for t in dry["data"]["tables"]],
            [(t["name"], t["rows"], t["cols"]) for t in ins["data"]["tables"]])

    def test_inspect_mode_writes_nothing(self):
        r, writes = self._run_recording(self._params(mode="inspect"), {})
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(writes, [], "inspect 仍在写库：%r" % (writes,))
        self.assertFalse(r["data"].get("wrote_db"), r["data"])

    def test_dry_run_false_still_reaches_import_path(self):
        """反向断言记录器有效：不传 dry_run 时确实会走到写库函数。

        只断言「记录器能记录到调用」——写库函数已被替换成空记录器，
        不会真的连 MySQL / 建库 / 灌数。
        """
        r, writes = self._run_recording(self._params(), {})
        self.assertTrue(writes, "记录器没有记录到任何写库调用，用例本身失效")
        self.assertIn("make_engine", writes)
        # 写库函数是空记录器，最终结果可能是 ok 也可能是 PARSE_FAILED；
        # 这条用例只验「修的是 dry_run 分支」，不依赖真实导入成功。
        self.assertIn("ok", r)


class CatalogIndexMergeTest(unittest.TestCase):
    """局部重建目录时，不能把同库其它表的索引抹掉。

    背景：plugin.py 只传「本次建的表」给 generate()，schema 被过滤，
    build_index 也只含这些表。以前直接覆盖 _index.json，
    往已有库再导一张表 → 该库其它表从索引里消失 →
    nl2s 的 check_tables 拿 _index.json 当权威，会把它们判成"表不存在"。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="e2s_index_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.path = os.path.join(self.tmp, "_index.json")

    def _write(self, obj):
        import json
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)

    def _read(self):
        import json
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def test_merge_keeps_other_tables(self):
        from plugins.e2s import catalog as cat
        self._write({"db": "d", "tables": [
            {"name": "a", "rows": 1, "cols": 2, "zh_desc": "旧A", "keywords": []},
            {"name": "b", "rows": 5, "cols": 3, "zh_desc": "旧B", "keywords": []},
        ]})
        new = {"db": "d", "tables": [
            {"name": "a", "rows": 9, "cols": 2, "zh_desc": "新A", "keywords": ["x"]},
        ]}
        merged = cat.merge_index(self.path, new, replaced={"a"})
        names = [t["name"] for t in merged["tables"]]
        self.assertEqual(names, ["a", "b"], merged)
        self.assertEqual(merged["tables"][0]["zh_desc"], "新A", "本次重建的表要用新数据")
        self.assertEqual(merged["tables"][1]["zh_desc"], "旧B", "其它表必须原样保留")

    def test_merge_adds_new_table(self):
        from plugins.e2s import catalog as cat
        self._write({"db": "d", "tables": [{"name": "a", "rows": 1, "cols": 1,
                                            "zh_desc": "A", "keywords": []}]})
        merged = cat.merge_index(
            self.path, {"db": "d", "tables": [{"name": "c", "rows": 2, "cols": 2,
                                               "zh_desc": "C", "keywords": []}]},
            replaced={"c"})
        self.assertEqual([t["name"] for t in merged["tables"]], ["a", "c"])

    def test_first_time_returns_new_index(self):
        from plugins.e2s import catalog as cat
        new = {"db": "d", "tables": [{"name": "a", "rows": 1, "cols": 1,
                                      "zh_desc": "A", "keywords": []}]}
        self.assertEqual(cat.merge_index(self.path, new, replaced={"a"}), new)

    def test_corrupt_index_falls_back_to_new(self):
        from plugins.e2s import catalog as cat
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("not json")
        new = {"db": "d", "tables": []}
        self.assertEqual(cat.merge_index(self.path, new, replaced=set()), new)


if __name__ == "__main__":
    unittest.main(verbosity=2)
