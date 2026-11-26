# -*- coding: utf-8 -*-
"""口径 Registry 离线校验（不连库、不调 LLM）。

锁四件事（2026-11-25，P1 指标）：
  1. 聚合完整：semantics / glossary / rules / faq 四类都能读到，不缺不丢；
  2. 指标检索：按 key、中文名、同义词都能命中；
  3. 指纹稳定：同输入同哈希；改任一内容 ⇒ 哈希必变（缓存失效的依据）；
  4. 有数据：excel_import 库的指标/术语/红线数量大于零，防止空库假绿。
"""
import json
import os
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from plugins.nl2s import semantics_registry as reg  # noqa: E402

DB = "excel_import"


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.d = reg.load(DB)

    def test_aggregates_all_sources(self):
        """四类口径都能读到，且 sources 如实反映存在性。"""
        self.assertTrue(self.d["sources"]["semantics"], "缺语义层")
        self.assertTrue(self.d["sources"]["glossary"], "缺术语表")
        self.assertTrue(self.d["sources"]["rules"], "缺红线")
        self.assertGreaterEqual(self.d["sources"]["faq_files"], 1, "缺 FAQ")
        self.assertGreater(len(reg.get_metrics(DB)), 0, "指标为空")
        self.assertGreater(len(reg.get_terms(DB)), 0, "术语为空")
        self.assertGreater(len((reg.get_rules(DB).get("kept") or [])), 0,
                           "红线为空")

    def test_get_metric_by_key_name_synonym(self):
        """指标三种检索方式都要命中。"""
        ms = reg.get_metrics(DB)
        m = ms[0]
        self.assertEqual(reg.get_metric(DB, m["key"])["key"], m["key"])
        self.assertEqual(reg.get_metric(DB, m["name"])["key"], m["key"])
        syn = (m.get("synonyms") or [None])[0]
        if syn:
            self.assertEqual(reg.get_metric(DB, syn)["key"], m["key"])
        self.assertIsNone(reg.get_metric(DB, "不存在的指标XYZ"))

    def test_fingerprint_stable_and_sensitive(self):
        """同内容同哈希；改一个字节哈希必变。"""
        a = reg.fingerprint(DB)
        reg._CACHE.clear()
        b = reg.fingerprint(DB)
        self.assertEqual(a, b, "同内容两次指纹不一致")
        # 用临时库模拟"内容变了"：复制一份，改一个字段，指纹必须不同
        with tempfile.TemporaryDirectory(prefix="regtest_") as td:
            src_sem = reg.paths(DB)["semantics"]
            with open(src_sem, "r", encoding="utf-8") as f:
                sem = json.load(f)
            notes = sem.get("notes")
            if isinstance(notes, list):
                sem["notes"] = notes + ["changed"]
            else:
                sem["notes"] = (notes or "") + " -changed-"
            fake = os.path.join(td, "semantics")
            os.makedirs(fake, exist_ok=True)
            with open(os.path.join(fake, DB + ".json"), "w",
                      encoding="utf-8") as f:
                json.dump(sem, f, ensure_ascii=False)
            old = reg.SEM_DIR
            try:
                reg.SEM_DIR = fake
                reg._CACHE.clear()
                c = reg.fingerprint(DB)
            finally:
                reg.SEM_DIR = old
                reg._CACHE.clear()
        self.assertNotEqual(a, c, "内容变了指纹没变——缓存永远不会失效")

    def test_missing_db_is_tolerated(self):
        """不存在的库不抛异常，返回空结构。"""
        d = reg.load("db_that_does_not_exist")
        self.assertEqual(d["db"], "db_that_does_not_exist")
        self.assertEqual(reg.get_metrics("db_that_does_not_exist"), [])
        self.assertIsInstance(reg.fingerprint("db_that_does_not_exist"), str)


class CompileTest(unittest.TestCase):
    """P0-3a：approved 指标的版本化编译产物。"""

    def test_only_approved_and_versioned(self):
        art = reg.compile(DB, write=False)
        self.assertEqual(art["db"], DB)
        self.assertEqual(art["registry_version"], reg.fingerprint(DB),
                         "产物版本必须等于当前内容指纹")
        keys = sorted(m["key"] for m in art["metrics"])
        self.assertEqual(keys, sorted(m["key"] for m in reg.get_approved_metrics(DB)))
        self.assertEqual(keys, ["paid_sales", "refund_amount"])
        for m in art["metrics"]:
            self.assertEqual(m["status"], "approved")
            self.assertGreaterEqual(m["version"], 1)
            self.assertTrue(m["owner"], "%s 缺 owner" % m["key"])
            self.assertTrue(m["golden_sql"], "%s 缺 golden_sql" % m["key"])
            for g in m["golden_sql"]:
                for f in ("id", "sql", "source"):
                    self.assertTrue(g.get(f), "%s golden 缺 %s" % (m["key"], f))
        for f in ("semantics", "glossary", "rules", "faq"):
            self.assertIn(f, art["source_fingerprints"])
            self.assertEqual(len(art["source_fingerprints"][f]), 16)

    def test_write_and_load_compiled(self):
        with tempfile.TemporaryDirectory(prefix="regcompile_") as td:
            art = reg.compile(DB, out_dir=td)
            p = os.path.join(td, DB + ".json")
            self.assertTrue(os.path.exists(p), "compile(write=True) 没落盘")
            old = reg.COMPILED_DIR
            try:
                reg.COMPILED_DIR = td
                loaded = reg.load_compiled(DB)
            finally:
                reg.COMPILED_DIR = old
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["registry_version"], art["registry_version"])
            self.assertEqual(len(loaded["metrics"]), len(art["metrics"]))

    def test_committed_artifact_not_stale(self):
        """仓库里的编译产物必须与当前内容一致（防改口径后忘重新编译）。"""
        p = os.path.join(reg.COMPILED_DIR, DB + ".json")
        if not os.path.exists(p):
            self.skipTest("未提交编译产物")
        art = reg.load_compiled(DB)
        self.assertEqual(art["registry_version"], reg.fingerprint(DB),
                         "编译产物已过期：python -m plugins.nl2s.semantics_registry "
                         "--compile %s" % DB)

    def test_missing_compiled_returns_none(self):
        old = reg.COMPILED_DIR
        try:
            reg.COMPILED_DIR = os.path.join(tempfile.gettempdir(), "_no_such_dir_x")
            self.assertIsNone(reg.load_compiled(DB))
        finally:
            reg.COMPILED_DIR = old


class LintGovernanceTest(unittest.TestCase):
    """P0-3a：lint 治理红线（approved 无 golden 即阻断）。"""

    def _tmp_sem(self, mutate):
        src = os.path.join(_ROOT, "data", "semantics", DB + ".json")
        with open(src, encoding="utf-8") as f:
            sem = json.load(f)
        mutate(sem)
        fd, p = tempfile.mkstemp(suffix=".json", prefix="semlint_")
        os.close(fd)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(sem, f, ensure_ascii=False)
        self.addCleanup(lambda: os.remove(p) if os.path.exists(p) else None)
        return p

    def _lint(self, p):
        from plugins.nl2s import semantics_lint as sl
        return sl.lint(p)

    def test_current_config_clean(self):
        p = os.path.join(_ROOT, "data", "semantics", DB + ".json")
        errs, _warns = self._lint(p)
        self.assertEqual(errs, [], "当前语义配置必须 lint 零错误")

    def test_approved_without_golden_blocks(self):
        def mut(sem):
            for m in sem["metrics"]:
                if m["key"] == "paid_sales":
                    m["golden_sql"] = []
        errs, _ = self._lint(self._tmp_sem(mut))
        self.assertTrue(any("approved" in e and "golden_sql" in e for e in errs), errs)

    def test_approved_without_owner_blocks(self):
        def mut(sem):
            for m in sem["metrics"]:
                if m["key"] == "paid_sales":
                    m["owner"] = ""
        errs, _ = self._lint(self._tmp_sem(mut))
        self.assertTrue(any("owner" in e for e in errs), errs)

    def test_draft_without_golden_is_ok(self):
        def mut(sem):
            for m in sem["metrics"]:
                if m["key"] == "gmv":
                    m["golden_sql"] = []
        errs, _ = self._lint(self._tmp_sem(mut))
        self.assertEqual([e for e in errs if "golden_sql" in e], [])

    def test_bad_status_blocks(self):
        def mut(sem):
            sem["metrics"][0]["status"] = "approved-ish"
        errs, _ = self._lint(self._tmp_sem(mut))
        self.assertTrue(any("status" in e for e in errs), errs)

    def test_bad_version_blocks(self):
        def mut(sem):
            sem["metrics"][0]["version"] = 0
        errs, _ = self._lint(self._tmp_sem(mut))
        self.assertTrue(any("version" in e for e in errs), errs)

    def test_golden_with_write_sql_blocks(self):
        def mut(sem):
            for m in sem["metrics"]:
                if m["key"] == "paid_sales":
                    m["golden_sql"] = [{"id": "g-bad", "source": "test",
                                        "sql": "UPDATE 04_fact_order SET x=1"}]
        errs, _ = self._lint(self._tmp_sem(mut))
        self.assertTrue(any("写/危险关键字" in e for e in errs), errs)

    def test_golden_with_multi_statement_blocks(self):
        def mut(sem):
            for m in sem["metrics"]:
                if m["key"] == "paid_sales":
                    m["golden_sql"] = [{"id": "g-multi", "source": "test",
                                        "sql": "SELECT 1; SELECT 2"}]
        errs, _ = self._lint(self._tmp_sem(mut))
        self.assertTrue(any("多条语句" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
