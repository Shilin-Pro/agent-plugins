# -*- coding: utf-8 -*-
"""知识库重建：不动数据、只重切块。

风险点不在"能不能跑"，而在三个静默错误：
  1. 重建把人工维护的中文说明冲掉（必须沿用 _index.json 现成的）
  2. 只导一张表时把同库其它表的块清掉（replace_db 的 deleted 统计）
  3. 口径块没有跟随 semantics（改口径后不重建，检索到的还是旧口径）
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from platform_app import learning as L  # noqa: E402
from pluginlib import schema_store as ss  # noqa: E402

SCHEMA = {"04_fact_order": {"rows": 20, "cols": [
    {"name": "order_id", "dtype": "INT", "enum": [], "samples": [], "nullable": False},
    {"name": "order_status", "dtype": "VARCHAR(32)",
     "enum": ["completed", "paid", "shipped", "refunded"], "samples": [], "nullable": False},
]},
    "02_dim_customer": {"rows": 20, "cols": [
        {"name": "customer_id", "dtype": "INT", "enum": [], "samples": [], "nullable": False}]}}

INDEX = [{"name": "04_fact_order", "rows": 20, "cols": 4,
          "zh_desc": "订单主表", "keywords": ["订单", "销售额"]},
         {"name": "02_dim_customer", "rows": 20, "cols": 2,
          "zh_desc": "客户表", "keywords": ["客户", "会员"]}]

SEM = {"status_groups": {"paid": ["completed", "paid", "shipped", "refunded"]},
       "metrics": [{"key": "paid_sales", "name": "销售额（实付）",
                    "synonyms": ["销售额", "营业额"],
                    "expr": "SUM(paid_amount)", "filters": ["is_deleted=0"]}],
       "notes": ["GMV 与销售额是两个指标"]}


class RebuildPlanTest(unittest.TestCase):
    def setUp(self):
        self.chunks = L.rebuild_plan("excel_import", SCHEMA, INDEX, SEM)

    def test_table_chunks_keep_curated_desc(self):
        t = [c for c in self.chunks
             if c["kind"] == "table" and c["table_name"] == "04_fact_order"][0]
        self.assertIn("订单主表", t["text"], "中文说明必须来自 _index.json")
        self.assertIn("order_status", t["text"])

    def test_metric_and_redline_chunks_follow_semantics(self):
        text = " ".join(c["text"] for c in self.chunks)
        self.assertIn("销售额（实付）", text)
        self.assertIn("SUM(paid_amount)", text)
        self.assertIn("GMV 与销售额是两个指标", text, "notes 必须进红线块")

    def test_all_index_tables_covered(self):
        tables = {c["table_name"] for c in self.chunks if c["kind"] == "table"}
        self.assertEqual(tables, {"04_fact_order", "02_dim_customer"})


class RebuildStoreTest(unittest.TestCase):
    def test_rebuild_replaces_stale_chunks(self):
        tmp = tempfile.mkdtemp(prefix="kbrebuild_")
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        st = ss.SchemaStore(os.path.join(tmp, "v.sqlite"))
        self.addCleanup(st.close)
        chunks = L.rebuild_plan("db", SCHEMA, INDEX, SEM)
        st.replace_db("db", chunks, do_embed=False)
        n1 = len(st.chunks("db"))
        # 结构变化：少了一张表 → 重建后旧块被清
        sc2 = {k: v for k, v in SCHEMA.items() if k == "04_fact_order"}
        ix2 = [t for t in INDEX if t["name"] == "04_fact_order"]
        chunks2 = L.rebuild_plan("db", sc2, ix2, SEM)
        stat = st.replace_db("db", chunks2, do_embed=False)
        # 02_dim_customer 的表级块被清（1 个）；口径/红线是库级的，保留
        self.assertEqual(stat["deleted"], 1, stat)
        self.assertLess(len(st.chunks("db")), n1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
