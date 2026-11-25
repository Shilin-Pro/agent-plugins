# -*- coding: utf-8 -*-
"""e2s 数据水位线（_batch_id / _synced_at）回归（2026-11-25 切片 A）。

水位线语义（由本文件钉住）：
  1. 一次 e2s run 一个 batch_id，同 run 多表共用（跨表撕裂可追溯的前提）；
  2. `_batch_id` = **最后写入这一行的批次**：插入打戳，更新也重新打戳；
     旧行保留旧批次号——这是将来 mirror 软删识别"本批未出现的旧行"的依据；
  3. 批次提交与水位线必须对账：库内 `_batch_id=本批` 的行数 == 调用方
     报告的落库行数（upsert 含被更新的行），且 `_synced_at` 不得为空；
     不一致如实进信封（batch.verified=false + warnings），不再静默。

跑法：python -m plugins.e2s.tests.test_watermark（不连 MySQL）
"""
import importlib.util
import os
import re
import sys
import types
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, ROOT)
CORE_PATH = os.path.join(os.path.dirname(ROOT),
                         "excel2mysql", "excel2mysql.py")

from plugins.e2s import plugin as e2s                 # noqa: E402
from plugins.e2s import catalog as cat                # noqa: E402


def _load_core():
    spec = importlib.util.spec_from_file_location("excel2mysql_core_wm", CORE_PATH)
    m = importlib.util.module_from_spec(spec)
    sys.modules["excel2mysql_core_wm"] = m
    spec.loader.exec_module(m)
    return m


class _Result(object):
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def fetchall(self):
        return self._rows

    def scalar(self):
        return self._scalar


class _Conn(object):
    """记录 SQL 文本的假连接；按 SQL 子串匹配返回可配置结果。"""

    def __init__(self, results=None):
        self.sqls = []
        self.commits = 0
        self._results = results or []      # [(sql子串, _Result)]
        self._default = _Result(rows=[], scalar=0)

    def execute(self, stmt, params=None):
        s = str(stmt)
        self.sqls.append((s, params))
        for substr, res in self._results:
            if substr in s:
                return res
        return self._default

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _engine(conn):
    return types.SimpleNamespace(connect=lambda: conn)


class BatchIdTest(unittest.TestCase):
    def test_format_and_uniqueness(self):
        b1 = e2s._new_batch_id()
        b2 = e2s._new_batch_id()
        self.assertRegex(b1, r"^b\d{14}-[0-9a-f]{6}$",
                         "批次号 = b+本地时间戳+6位随机：%r" % b1)
        self.assertNotEqual(b1, b2, "两次发号不得相同")
        self.assertLessEqual(len(b1), 64, "必须放得进 VARCHAR(64)")


class DropCreateDDLTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = _load_core()

    def test_add_batch_true_includes_columns(self):
        p = mock.Mock()
        p.name, p.dtype, p.nullable = "order_id", "VARCHAR(32)", True
        ddl = self.core.drop_and_create(_engine(_Conn()), "db", "t_fact", [p],
                                        add_batch=True)
        self.assertIn("`_batch_id` VARCHAR(64) NULL", ddl)
        self.assertIn("`_synced_at` DATETIME NULL", ddl)

    def test_default_has_no_batch_columns(self):
        p = mock.Mock()
        p.name, p.dtype, p.nullable = "order_id", "VARCHAR(32)", True
        ddl = self.core.drop_and_create(_engine(_Conn()), "db", "t_fact", [p])
        self.assertNotIn("_batch_id", ddl, "默认行为不变：CLI/webapp 老路径不带水位线")
        self.assertNotIn("_synced_at", ddl)


class EnsureWatermarkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = _load_core()

    def test_missing_columns_added(self):
        conn = _Conn()          # information_schema 查询返回空 → 两列都缺
        ok = self.core.ensure_watermark(_engine(conn), "db", "t_fact")
        self.assertTrue(ok)
        alters = [s for s, _ in conn.sqls if "ADD COLUMN" in s]
        self.assertEqual(len(alters), 2, "缺两列应发两条 ALTER：%s" % alters)
        self.assertTrue(any("_batch_id" in s for s, _ in conn.sqls))
        self.assertTrue(any("_synced_at" in s for s, _ in conn.sqls))
        self.assertEqual(conn.commits, 1)

    def test_existing_columns_noop(self):
        conn = _Conn(results=[("information_schema.columns",
                               _Result(rows=[("_batch_id",), ("_synced_at",)]))])
        ok = self.core.ensure_watermark(_engine(conn), "db", "t_fact")
        self.assertTrue(ok)
        self.assertFalse(any("ADD COLUMN" in s for s, _ in conn.sqls),
                         "列已齐不得重复 ALTER")


class InsertStampTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = _load_core()

    def _df(self):
        import pandas as pd
        return pd.DataFrame({"order_id": ["SO1", "SO2"], "amount": [10, 20]})

    def test_stamp_columns_and_values(self):
        conn = _Conn()
        self.core.insert_data(_engine(conn), "db", "t_fact", self._df(),
                              batch_id="b20261125-dummy1", synced_at="2026-11-25 12:00:00")
        ins = [s for s, _ in conn.sqls if s.startswith("INSERT INTO")]
        self.assertEqual(len(ins), 1)
        self.assertIn("`_batch_id`", ins[0])
        self.assertIn("`_synced_at`", ins[0])
        recs = dict(conn.sqls)[ins[0]]
        self.assertTrue(recs and recs[0]["_batch_id"] == "b20261125-dummy1",
                        "每条记录都要带批次常量：%r" % (recs and recs[0]))

    def test_no_batch_by_default(self):
        conn = _Conn()
        self.core.insert_data(_engine(conn), "db", "t_fact", self._df())
        ins = [s for s, _ in conn.sqls if s.startswith("INSERT INTO")]
        self.assertNotIn("_batch_id", ins[0], "不带 batch_id 时行为与旧版一致")


class UpsertStampTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = _load_core()

    def test_update_restamps_watermark(self):
        import pandas as pd
        df = pd.DataFrame({"order_id": ["SO1", "SO2"], "amount": [10, 20]})
        conn = _Conn(results=[("SELECT `order_id`",
                               _Result(rows=[("SO2",)]))])
        stat = self.core.upsert_data(_engine(conn), "db", "t_fact", df,
                                     key="order_id",
                                     batch_id="b20261125-dummy2",
                                     synced_at="2026-11-25 12:01:00")
        # 插入列含水位线；UPDATE 集也必须含——更新行重新打戳，旧批次才作废
        ins = [s for s, _ in conn.sqls if s.startswith("INSERT INTO")]
        self.assertEqual(len(ins), 1)
        self.assertIn("`_batch_id`", ins[0])
        self.assertIn("`_synced_at`", ins[0])
        self.assertIn("`_batch_id`=VALUES(`_batch_id`)", ins[0],
                      "更新行必须重新打戳：%s" % ins[0])
        self.assertIn("`_synced_at`=VALUES(`_synced_at`)", ins[0])
        self.assertEqual(stat["stamped"], 2)
        self.assertEqual(stat["inserted"] + stat["updated"], stat["stamped"])
        self.assertEqual(stat["batch_id"], "b20261125-dummy2")
        self.assertFalse(any(s.strip().upper().startswith("DELETE")
                             for s, _ in conn.sqls), "仍然不发 DELETE")


class VerifyStampTest(unittest.TestCase):
    # 匹配器顺序：`_synced_at` IS NULL 的查询也含 "COUNT(*)..._batch_id"，
    # 必须把更具体的子串放前面，否则两条查询命中同一个结果
    def test_consistent_when_counts_match(self):
        conn = _Conn(results=[("`_synced_at` IS NULL", _Result(scalar=0)),
                              ("COUNT(*) FROM `t_fact` WHERE `_batch_id`",
                               _Result(scalar=2))])
        out = e2s._verify_batch_stamp(_engine(conn), "db", "t_fact",
                                      "b20261125-dummy3", 2)
        self.assertTrue(out["consistent"])
        self.assertEqual(out["stamped"], 2)
        self.assertEqual(out["expected"], 2)

    def test_inconsistent_when_stamped_less(self):
        conn = _Conn(results=[("`_synced_at` IS NULL", _Result(scalar=0)),
                              ("COUNT(*) FROM `t_fact` WHERE `_batch_id`",
                               _Result(scalar=1))])
        out = e2s._verify_batch_stamp(_engine(conn), "db", "t_fact",
                                      "b20261125-dummy4", 2)
        self.assertFalse(out["consistent"],
                         "stamped=1 < expected=2（典型 chunk 半写入）必须判不一致")

    def test_inconsistent_when_synced_at_null(self):
        conn = _Conn(results=[("`_synced_at` IS NULL", _Result(scalar=1)),
                              ("COUNT(*) FROM `t_fact` WHERE `_batch_id`",
                               _Result(scalar=2))])
        out = e2s._verify_batch_stamp(_engine(conn), "db", "t_fact",
                                      "b20261125-dummy5", 2)
        self.assertFalse(out["consistent"], "水位线时间戳为空的行不算打上戳")

    def test_engine_error_reported_not_raised(self):
        eng = mock.Mock()
        eng.connect.side_effect = RuntimeError("boom")
        out = e2s._verify_batch_stamp(eng, "db", "t_fact", "bx", 2)
        self.assertFalse(out["consistent"])
        self.assertIn("error", out, "查询失败单独记 error，不冒充'不一致'也不炸信封")


class EnvelopeBatchTest(unittest.TestCase):
    """全链路（fake core）：批次发号 → 打戳参数透传 → 信封 batch 对象。"""

    def _run(self, mode, stat, verify_override=None):
        import tempfile, shutil
        tmp = tempfile.mkdtemp(prefix="e2s_wm_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        old_roots = os.environ.get("E2S_ALLOWED_ROOTS")
        os.environ["E2S_ALLOWED_ROOTS"] = tmp
        self.addCleanup(
            lambda: (os.environ.pop("E2S_ALLOWED_ROOTS", None)
                     if old_roots is None
                     else os.environ.__setitem__("E2S_ALLOWED_ROOTS", old_roots)))
        csv = os.path.join(tmp, "wm.csv")
        with open(csv, "w", encoding="utf-8-sig", newline="") as f:
            f.write("order_id,customer\nSO1,张三\nSO2,李四\n")
        core = e2s._paths.load_core()

        seen = {}
        def _fake_upsert(engine, db, table, df, key=None, batch_id=None,
                         synced_at=None):
            seen.update(batch_id=batch_id, synced_at=synced_at, table=table)
            return dict(stat, batch_id=batch_id)

        def _fake_verify(engine, db, table, bid, expected):
            seen["verify"] = {"table": table, "batch_id": bid,
                              "expected": expected}
            if verify_override is not None:
                return dict(verify_override)
            return {"table": table, "expected": expected, "stamped": expected,
                    "synced_null": 0, "consistent": True}

        with mock.patch.object(core, "make_engine", return_value=mock.Mock()), \
             mock.patch.object(core, "ensure_database"), \
             mock.patch.object(core, "ensure_unique_key"), \
             mock.patch.object(core, "ensure_watermark", return_value=True), \
             mock.patch.object(core, "upsert_data", side_effect=_fake_upsert), \
             mock.patch.object(e2s, "_check_upsert_shape", return_value=None), \
             mock.patch.object(e2s, "_verify_batch_stamp",
                               side_effect=_fake_verify), \
             mock.patch.object(cat, "generate", return_value={
                 "catalog_path": tmp, "index_path": "", "md_files": [],
                 "tables": [], "chunks": []}), \
             mock.patch.object(e2s, "_ingest_chunks", return_value={"ok": True}):
            env = e2s.run({"db": "testdb", "path": csv, "mode": mode,
                           "table": "04_fact_order"}, {"data_dir": tmp})
        return env, seen

    def test_upsert_batch_flows_through(self):
        env, seen = self._run("upsert", {"inserted": 1, "updated": 1,
                                         "rows": 2, "key": "order_id"})
        self.assertTrue(env.get("ok"), env.get("error"))
        data = env["data"]
        self.assertIn("batch", data, "信封必须带 batch 对象")
        b = data["batch"]
        self.assertRegex(b["batch_id"], r"^b\d{14}-[0-9a-f]{6}$")
        self.assertTrue(b["verified"])
        self.assertEqual(b["tables"][0]["expected"], 2,
                         "对账 expected = inserted+updated")
        self.assertEqual(seen["batch_id"], b["batch_id"],
                         "发给写入层的批次号与信封一致")
        self.assertIsNotNone(seen["synced_at"])
        self.assertEqual(data["tables"][0]["batch_id"], b["batch_id"])
        self.assertEqual(seen["verify"]["batch_id"], b["batch_id"])

    def test_mismatch_surfaces_as_warning_not_silence(self):
        bad = {"table": "04_fact_order", "expected": 2, "stamped": 1,
               "synced_null": 0, "consistent": False}
        env, _ = self._run("upsert", {"inserted": 1, "updated": 1,
                                      "rows": 2, "key": "order_id"},
                           verify_override=bad)
        self.assertTrue(env.get("ok"), "对账不改 ok（数据可能已部分落库），但要如实上报")
        b = env["data"]["batch"]
        self.assertFalse(b["verified"])
        warns = " ".join(env["data"].get("warnings") or [])
        self.assertIn("水位线对账不一致", warns)
        self.assertIn(b["batch_id"], warns)


if __name__ == "__main__":
    unittest.main(verbosity=2)
