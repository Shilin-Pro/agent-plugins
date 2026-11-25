# -*- coding: utf-8 -*-
"""e2s 增量更新（mode=upsert）语义回归。

2026-11-24 用户拍板的三条语义：
  1. 冲突键 = 业务主键 detect_pk（形如 *_id、每行唯一）；
  2. 新文件没有的旧行 **保留**（只增改不删）；
  3. 结构（列集合/类型）不一致 → 拒绝，要求 mode=import 全量覆盖。

本文件用 mock engine / fake core 验证决策逻辑，不连 MySQL、不调 LLM。
真正需要 MySQL 的原语（ensure_unique_key / upsert_data）单独在
test_upsert_sql.py 里用 SQL 文本断言验证。

跑法：
    python -m plugins.e2s.tests.test_upsert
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

from plugins.e2s import plugin as e2s                  # noqa: E402
from plugins.e2s import catalog as cat                 # noqa: E402


class ShapeCheckTest(unittest.TestCase):
    """结构预检：列集合/类型不一致一律拒绝。"""

    @staticmethod
    def _profile(name, dtype):
        p = mock.Mock()
        p.name, p.dtype = name, dtype
        return p

    def _engine(self, columns):
        """假 engine：sqlalchemy.inspect(engine) 返回假 inspector。"""
        insp = mock.Mock()
        insp.has_table.return_value = True
        insp.get_columns.return_value = [
            {"name": n, "type": t} for n, t in columns]
        eng = mock.Mock()
        with mock.patch("sqlalchemy.inspect", return_value=insp):
            yield eng

    def test_table_missing_rejected(self):
        insp = mock.Mock()
        insp.has_table.return_value = False
        eng = mock.Mock()
        with mock.patch("sqlalchemy.inspect", return_value=insp):
            err = e2s._check_upsert_shape(
                eng, "db", "04_fact_order", [self._profile("order_id", "VARCHAR(32)")])
        self.assertIsNotNone(err)
        self.assertIn("不存在", err)

    def test_new_column_rejected(self):
        eng_iter = self._engine([("order_id", "VARCHAR(32)"),
                                 ("amount", "DECIMAL(10,2)")])
        eng = next(eng_iter)
        with mock.patch("sqlalchemy.inspect", return_value=mock.Mock(
                has_table=mock.Mock(return_value=True),
                get_columns=mock.Mock(return_value=[
                    {"name": "order_id", "type": "VARCHAR(32)"},
                    {"name": "amount", "type": "DECIMAL(10,2)"}]))):
            err = e2s._check_upsert_shape(
                eng, "db", "t", [self._profile("order_id", "VARCHAR(32)"),
                                 self._profile("amount", "DECIMAL(10,2)"),
                                 self._profile("new_col", "INT")])
        self.assertIsNotNone(err)
        self.assertIn("新增", err)
        self.assertIn("new_col", err)
        self.assertIn("mode=import", err)

    def test_missing_column_rejected(self):
        eng = mock.Mock()
        with mock.patch("sqlalchemy.inspect", return_value=mock.Mock(
                has_table=mock.Mock(return_value=True),
                get_columns=mock.Mock(return_value=[
                    {"name": "order_id", "type": "VARCHAR(32)"},
                    {"name": "amount", "type": "DECIMAL(10,2)"}]))):
            err = e2s._check_upsert_shape(
                eng, "db", "t", [self._profile("order_id", "VARCHAR(32)")])
        self.assertIsNotNone(err)
        self.assertIn("缺失", err)
        self.assertIn("amount", err)

    def test_type_family_change_rejected(self):
        eng = mock.Mock()
        with mock.patch("sqlalchemy.inspect", return_value=mock.Mock(
                has_table=mock.Mock(return_value=True),
                get_columns=mock.Mock(return_value=[
                    {"name": "order_id", "type": "VARCHAR(32)"},
                    {"name": "amount", "type": "DECIMAL(10,2)"}]))):
            err = e2s._check_upsert_shape(
                eng, "db", "t", [self._profile("order_id", "VARCHAR(32)"),
                                 self._profile("amount", "DATETIME")])
        self.assertIsNotNone(err)
        self.assertIn("类型不一致", err)

    def test_length_change_ok(self):
        """VARCHAR(32)→VARCHAR(64) 是同一大类，不该拒绝。"""
        eng = mock.Mock()
        with mock.patch("sqlalchemy.inspect", return_value=mock.Mock(
                has_table=mock.Mock(return_value=True),
                get_columns=mock.Mock(return_value=[
                    {"name": "order_id", "type": "VARCHAR(32)"},
                    {"name": "amount", "type": "DECIMAL(10,2)"}]))):
            err = e2s._check_upsert_shape(
                eng, "db", "t", [self._profile("order_id", "VARCHAR(64)"),
                                 self._profile("amount", "DECIMAL(12,2)")])
        self.assertIsNone(err)

    def test_physical_columns_ignored(self):
        """_id/_imported_at 是物理列，新文件不含也OK。"""
        eng = mock.Mock()
        with mock.patch("sqlalchemy.inspect", return_value=mock.Mock(
                has_table=mock.Mock(return_value=True),
                get_columns=mock.Mock(return_value=[
                    {"name": "_id", "type": "BIGINT"},
                    {"name": "_imported_at", "type": "DATETIME"},
                    {"name": "order_id", "type": "VARCHAR(32)"}]))):
            err = e2s._check_upsert_shape(
                eng, "db", "t", [self._profile("order_id", "VARCHAR(32)")])
        self.assertIsNone(err)


class BusinessKeyTest(unittest.TestCase):
    """业务主键推断：与 catalog.detect_pk 同口径。"""

    def test_picks_order_id(self):
        import pandas as pd
        df = pd.DataFrame({"order_id": ["SO1", "SO2"],
                           "customer": ["张三", "李四"]})
        self.assertEqual(e2s._pick_business_key("04_fact_order", df, None),
                         "order_id")

    def test_dup_values_still_pick_key(self):
        """重复主键仍要识别出键——去重是下一步的事，不该误报"无主键"。"""
        import pandas as pd
        df = pd.DataFrame({"order_id": ["SO1", "SO1"],
                           "customer": ["张三", "李四"]})
        self.assertEqual(e2s._pick_business_key("04_fact_order", df, None),
                         "order_id")

    def test_non_id_column_no_key(self):
        import pandas as pd
        df = pd.DataFrame({"customer": ["张三", "李四"]})
        self.assertEqual(e2s._pick_business_key("04_fact_order", df, None), "")


class DedupTest(unittest.TestCase):
    """按主键去重：保留最后一行，NULL 主键显式报出。"""

    def test_keep_last(self):
        import pandas as pd
        df = pd.DataFrame({"order_id": ["SO1", "SO1", "SO2"],
                           "amount": [10, 99, 20]})
        clean, stat = e2s._dedup_by_key(df, "order_id")
        self.assertEqual(stat, {"dropped": 1, "null_rows": 0})
        self.assertEqual(len(clean), 2)
        row = clean[clean.order_id == "SO1"].iloc[0]
        self.assertEqual(row["amount"], 99, "后面的修订应覆盖前面的")

    def test_null_key_reported(self):
        import pandas as pd
        df = pd.DataFrame({"order_id": ["SO1", None], "amount": [10, 20]})
        clean, stat = e2s._dedup_by_key(df, "order_id")
        self.assertEqual(stat["null_rows"], 1)
        self.assertEqual(len(clean), 2)   # 不去 NULL，交给上层报错

    def test_no_dup(self):
        import pandas as pd
        df = pd.DataFrame({"order_id": ["SO1", "SO2"], "amount": [10, 20]})
        clean, stat = e2s._dedup_by_key(df, "order_id")
        self.assertEqual(stat["dropped"], 0)
        self.assertEqual(len(clean), 2)

    def test_entity_mismatch_no_key(self):
        """product_id 不能当订单表的主键（实体不匹配）。"""
        import pandas as pd
        df = pd.DataFrame({"product_id": ["P1", "P2"]})
        self.assertEqual(e2s._pick_business_key("04_fact_order", df, None), "")


class UpsertFlowTest(unittest.TestCase):
    """端到端：mode=upsert 走 upsert_data、不 DROP、计数带回。"""

    def test_upsert_does_not_drop_and_reports_counts(self):
        import pandas as pd
        tmp = tempfile.mkdtemp(prefix="e2s_upsert_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        old_roots = os.environ.get("E2S_ALLOWED_ROOTS")
        os.environ["E2S_ALLOWED_ROOTS"] = tmp
        self.addCleanup(
            lambda: (os.environ.pop("E2S_ALLOWED_ROOTS", None)
                     if old_roots is None
                     else os.environ.__setitem__("E2S_ALLOWED_ROOTS", old_roots)))
        csv = os.path.join(tmp, "upsert_probe.csv")
        with open(csv, "w", encoding="utf-8-sig", newline="") as f:
            f.write("order_id,customer\nSO1,张三\nSO2,李四\n")
        try:
            core = e2s._paths.load_core()
        except ImportError as e:
            self.skipTest("缺 excel2mysql core: %s" % e)

        calls = {"drop": 0, "insert": 0, "upsert": 0}
        fake_stat = {"inserted": 1, "updated": 1, "rows": 2, "key": "order_id"}
        with mock.patch.object(core, "make_engine", return_value=mock.Mock()), \
             mock.patch.object(core, "ensure_database"), \
             mock.patch.object(core, "drop_and_create",
                               side_effect=lambda *a, **k: calls.__setitem__("drop", 1)), \
             mock.patch.object(core, "insert_data",
                               side_effect=lambda *a, **k: calls.__setitem__("insert", 1)), \
             mock.patch.object(core, "ensure_unique_key"), \
             mock.patch.object(core, "ensure_watermark", return_value=True), \
             mock.patch.object(core, "upsert_data",
                               side_effect=lambda *a, **k: (
                                   calls.__setitem__("upsert", 1), fake_stat)[1]), \
             mock.patch.object(e2s, "_check_upsert_shape", return_value=None), \
             mock.patch.object(cat, "generate", return_value={
                 "catalog_path": tmp, "index_path": "", "md_files": [],
                 "tables": [], "chunks": []}), \
             mock.patch.object(e2s, "_ingest_chunks", return_value={"ok": True}):
            env = e2s.run({"db": "testdb", "path": csv, "mode": "upsert",
                           "table": "04_fact_order"}, {"data_dir": tmp})

        self.assertTrue(env.get("ok"), env.get("error"))
        data = env["data"]
        self.assertEqual(data["mode"], "upsert")
        self.assertEqual(calls, {"drop": 0, "insert": 0, "upsert": 1})
        self.assertEqual(data["tables"][0]["inserted"], 1)
        self.assertEqual(data["tables"][0]["updated"], 1)

    def test_duplicate_rows_deduped_before_upsert(self):
        """批内重复主键 → 去重后只写一行，统计里报告丢弃数。"""
        tmp = tempfile.mkdtemp(prefix="e2s_dedup_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        old_roots = os.environ.get("E2S_ALLOWED_ROOTS")
        os.environ["E2S_ALLOWED_ROOTS"] = tmp
        self.addCleanup(
            lambda: (os.environ.pop("E2S_ALLOWED_ROOTS", None)
                     if old_roots is None
                     else os.environ.__setitem__("E2S_ALLOWED_ROOTS", old_roots)))
        csv = os.path.join(tmp, "dup.csv")
        with open(csv, "w", encoding="utf-8-sig", newline="") as f:
            f.write("order_id,customer\nSO1,旧值\nSO1,新值\nSO2,李四\n")
        try:
            core = e2s._paths.load_core()
        except ImportError as e:
            self.skipTest("缺 excel2mysql core: %s" % e)

        seen = {}
        def _capture(engine, db, table, df, key=None, batch_id=None,
                     synced_at=None):
            seen["df"] = df.copy()
            seen["batch_id"] = batch_id
            return {"inserted": 2, "updated": 0, "rows": len(df), "key": key,
                    "batch_id": batch_id, "stamped": 2}

        with mock.patch.object(core, "make_engine", return_value=mock.Mock()), \
             mock.patch.object(core, "ensure_database"), \
             mock.patch.object(core, "ensure_unique_key"), \
             mock.patch.object(core, "ensure_watermark", return_value=True), \
             mock.patch.object(core, "upsert_data", side_effect=_capture), \
             mock.patch.object(e2s, "_check_upsert_shape", return_value=None), \
             mock.patch.object(cat, "generate", return_value={
                 "catalog_path": tmp, "index_path": "", "md_files": [],
                 "tables": [], "chunks": []}), \
             mock.patch.object(e2s, "_ingest_chunks", return_value={"ok": True}):
            env = e2s.run({"db": "testdb", "path": csv, "mode": "upsert",
                           "table": "04_fact_order"}, {"data_dir": tmp})

        self.assertTrue(env.get("ok"), env.get("error"))
        self.assertEqual(len(seen["df"]), 2, "3 行输入应去重成 2 行")
        so1 = seen["df"][seen["df"].order_id == "SO1"].iloc[0]
        self.assertEqual(so1["customer"], "新值")
        self.assertEqual(env["data"]["tables"][0]["dedup_dropped"], 1)

    def test_schema_mismatch_blocks_upsert(self):
        """结构不一致 → SCHEMA_MISMATCH，绝不写库。"""
        tmp = tempfile.mkdtemp(prefix="e2s_upsert_bad_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        old_roots = os.environ.get("E2S_ALLOWED_ROOTS")
        os.environ["E2S_ALLOWED_ROOTS"] = tmp
        self.addCleanup(
            lambda: (os.environ.pop("E2S_ALLOWED_ROOTS", None)
                     if old_roots is None
                     else os.environ.__setitem__("E2S_ALLOWED_ROOTS", old_roots)))
        csv = os.path.join(tmp, "bad.csv")
        with open(csv, "w", encoding="utf-8-sig", newline="") as f:
            f.write("order_id,new_col\nSO1,x\nSO2,y\n")
        try:
            core = e2s._paths.load_core()
        except ImportError as e:
            self.skipTest("缺 excel2mysql core: %s" % e)

        wrote = []
        with mock.patch.object(core, "make_engine", return_value=mock.Mock()), \
             mock.patch.object(core, "ensure_database"), \
             mock.patch.object(core, "ensure_unique_key",
                               side_effect=lambda *a, **k: wrote.append("uniq")), \
             mock.patch.object(core, "ensure_watermark", return_value=True), \
             mock.patch.object(core, "upsert_data",
                               side_effect=lambda *a, **k: wrote.append("upsert")), \
             mock.patch.object(e2s, "_check_upsert_shape",
                               return_value="列集合不一致：新增 ['new_col']"):
            env = e2s.run({"db": "testdb", "path": csv, "mode": "upsert"},
                          {"data_dir": tmp})
        self.assertFalse(env.get("ok"))
        self.assertIn("SCHEMA_MISMATCH", (env.get("error") or {}).get("code", ""),
                      "实际错误：%s" % env.get("error"))
        self.assertEqual(wrote, [], "预检失败后不得建索引/写数据")


if __name__ == "__main__":
    unittest.main(verbosity=2)
