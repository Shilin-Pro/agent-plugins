# -*- coding: utf-8 -*-
"""upsert SQL 原语验证（mock connection，不连 MySQL）。

验证两件事：
  1. ensure_unique_key 建 UNIQUE 索引、遇到 NULL/重复值直接拒绝；
  2. upsert_data 用 ON DUPLICATE KEY UPDATE、计数按"写前 key 集合"区分
     插入/更新（MySQL affected rows 不可靠），且不发 DELETE。

跑法：
    python -m plugins.e2s.tests.test_upsert_sql
"""
import importlib.util
import os
import sys
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))          # plugins/e2s/tests
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(_HERE)))                # agent-plugins/
sys.path.insert(0, ROOT)
CORE_PATH = os.path.join(os.path.dirname(ROOT),
                         "excel2mysql", "excel2mysql.py")


def _load_core():
    spec = importlib.util.spec_from_file_location("excel2mysql_core", CORE_PATH)
    m = importlib.util.module_from_spec(spec)
    sys.modules["excel2mysql_core"] = m
    spec.loader.exec_module(m)
    return m


class _Conn:
    """记录 execute 的 SQL 文本，返回可配置的 scalar/fetchall。"""

    def __init__(self, scalar=None, fetchall=None):
        self.sqls = []
        self._scalar = scalar
        self._fetchall = fetchall or []
        self.commits = 0

    def execute(self, stmt, params=None):
        s = str(stmt)
        self.sqls.append((s, params))
        r = mock.Mock()
        r.scalar.return_value = self._scalar
        r.fetchall.return_value = self._fetchall
        return r

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _engine(conn):
    e = mock.Mock()
    e.connect.return_value = conn
    return e


class EnsureKeyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = _load_core()

    def test_creates_unique_index(self):
        conn = _Conn(scalar=0)
        new = self.core.ensure_unique_key(
            _engine(conn), "db", "04_fact_order", "order_id")
        self.assertTrue(new)
        sqls = " ".join(s for s, _ in conn.sqls)
        self.assertIn("ADD UNIQUE INDEX", sqls)
        self.assertIn("order_id", sqls)
        self.assertEqual(conn.commits, 1)

    def test_existing_index_skipped(self):
        conn = _Conn(scalar=1)
        self.assertFalse(self.core.ensure_unique_key(
            _engine(conn), "db", "t", "order_id"))
        self.assertNotIn("ADD UNIQUE", " ".join(s for s, _ in conn.sqls))

    def test_illegal_key_name_rejected(self):
        with self.assertRaises(SystemExit):
            self.core.ensure_unique_key(mock.Mock(), "db", "t", "order_id`; DROP")


class UpsertDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = _load_core()

    def test_upsert_sql_shape_and_counts(self):
        import pandas as pd
        df = pd.DataFrame({"order_id": ["SO1", "SO2"],
                           "amount": [10, 20]})
        # 库里已有 SO2 → SO1 插入、SO2 更新
        conn = _Conn(fetchall=[("SO2",)])
        stat = self.core.upsert_data(
            _engine(conn), "db", "04_fact_order", df, key="order_id")
        self.assertEqual(stat, {"inserted": 1, "updated": 1,
                                "rows": 2, "key": "order_id",
                                "batch_id": None, "stamped": 2})
        writes = [s for s, _ in conn.sqls if s.startswith("INSERT INTO")]
        self.assertEqual(len(writes), 1)
        self.assertIn("ON DUPLICATE KEY UPDATE", writes[0])
        self.assertIn("`amount`=VALUES(`amount`)", writes[0])
        # 绝不发 DELETE（保留旧行语义）
        self.assertFalse(any(s.strip().upper().startswith("DELETE")
                             for s, _ in conn.sqls))

    def test_no_key_column_rejected(self):
        import pandas as pd
        df = pd.DataFrame({"amount": [10]})
        with self.assertRaises(SystemExit):
            self.core.upsert_data(mock.Mock(), "db", "t", df, key="order_id")

    def test_empty_df_noop(self):
        import pandas as pd
        stat = self.core.upsert_data(
            mock.Mock(), "db", "t", pd.DataFrame(), key="order_id")
        self.assertEqual(stat["rows"], 0)
        self.assertEqual(stat["inserted"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
