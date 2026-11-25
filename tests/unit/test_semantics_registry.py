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


if __name__ == "__main__":
    unittest.main(verbosity=2)
