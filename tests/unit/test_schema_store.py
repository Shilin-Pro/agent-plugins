# -*- coding: utf-8 -*-
"""schema 知识块存储（pluginlib/schema_store）。

这块的风险不在"能不能写进去"，而在三个容易静默出错的地方：
  1. 内容没变却重复向量化 → 每次导入都要等十几秒
  2. 重新导入后旧块没清 → 删掉的表还在被召回
  3. Ollama 挂了直接抛 → 把导入也带崩（数据其实已经进库了）

这三种都在这里钉死。
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from pluginlib import schema_store as ss  # noqa: E402


class SchemaStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="schema_store_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.st = ss.SchemaStore(os.path.join(self.tmp, "s.sqlite"))
        self.addCleanup(self.st.close)

    def _chunk(self, kind, table, heading, text):
        return {"kind": kind, "table_name": table, "heading": heading,
                "text": text, "payload": "{}"}

    def test_insert_and_stats(self):
        self.st.replace_db("d", [
            self._chunk("table", "t1", "t1", "表 t1 订单"),
            self._chunk("redline", "", "redlines", "只读；LIMIT"),
        ], do_embed=False)
        stats = {(x["kind"]): x for x in self.st.stats("d")}
        self.assertEqual(stats["table"]["n"], 1)
        self.assertEqual(stats["redline"]["n"], 1)
        # 没做向量化，no_vec 应等于总数
        self.assertEqual(stats["table"]["no_vec"], 1)

    def test_unchanged_content_is_skipped(self):
        chunks = [self._chunk("table", "t1", "t1", "表 t1 订单")]
        first = self.st.replace_db("d", chunks, do_embed=False)
        self.assertEqual(first["inserted"], 1)
        # 再写一次：没有向量可比，sha 变了才重建；同名同内容应识别为 updated
        second = self.st.replace_db("d", chunks, do_embed=False)
        self.assertEqual(second["inserted"], 0)
        self.assertEqual(second["updated"], 1)

    def test_search_text_keyword_fallback(self):
        """没有 embedding 服务时，search_text 仍要能按关键词召回（不能全空）。"""
        self.st.replace_db("d", [
            self._chunk("table", "04_fact_order", "04_fact_order",
                        "订单表：order_status 订单状态，order_time 下单时间"),
            self._chunk("metric", "", "order_count", "订单数：COUNT(DISTINCT order_id)"),
            self._chunk("redline", "", "redlines", "退款不计入销售额"),
        ], do_embed=False)
        hits = self.st.search_text("d", "订单状态 order_status", k=2)
        self.assertTrue(hits, "关键词通道应有召回")
        self.assertEqual(hits[0]["table_name"], "04_fact_order")
        self.assertEqual(hits[0]["via"], "keyword")

    def test_search_text_ranks_metric(self):
        self.st.replace_db("d", [
            self._chunk("table", "04_fact_order", "04_fact_order", "订单表"),
            self._chunk("metric", "", "order_count", "订单数：订单状态只算已完成"),
        ], do_embed=False)
        hits = self.st.search_text("d", "订单数口径", k=3)
        self.assertTrue(any(h["kind"] == "metric" for h in hits), hits)

    def test_glossary_hits_contract(self):
        """nl2s 预取依赖的公开接口：必须返回 term/tables/formula 且不超预算。"""
        self.st.replace_db("d", [
            self._chunk("table", "04_fact_order", "04_fact_order",
                        "订单表：order_status 订单状态，paid_amount 实付金额"),
            self._chunk("redline", "", "redlines",
                        "退款不计入销售额；统计状态必须用完整状态组"),
        ], do_embed=False)
        hits = self.st.glossary_hits("d", "退款是否计入销售额", k=2,
                                     budget_chars=500)
        self.assertTrue(hits, "关键词通道应有召回")
        for h in hits:
            self.assertIn("term", h)
            self.assertIn("tables", h)
            self.assertIn("formula", h)
            self.assertEqual(h["source"], "schema_chunk")
        self.assertTrue(any("退款" in h["formula"] for h in hits), hits)
        # 预算必须真的生效：给 1 个字符时不能硬塞整段
        self.assertEqual(self.st.glossary_hits("d", "退款是否计入销售额",
                                              k=2, budget_chars=1), [])

    def test_removed_table_chunks_are_deleted(self):
        self.st.replace_db("d", [
            self._chunk("table", "t1", "t1", "表 t1"),
            self._chunk("table", "t2", "t2", "表 t2"),
        ], do_embed=False)
        stat = self.st.replace_db("d", [
            self._chunk("table", "t1", "t1", "表 t1"),
        ], do_embed=False)
        self.assertEqual(stat["deleted"], 1)
        names = [c["table_name"] for c in self.st.chunks("d")]
        self.assertEqual(names, ["t1"])

    def test_db_isolation(self):
        self.st.replace_db("d1", [self._chunk("table", "t", "t", "A")], do_embed=False)
        self.st.replace_db("d2", [self._chunk("table", "t", "t", "B")], do_embed=False)
        self.assertEqual(len(self.st.chunks("d1")), 1)
        self.assertEqual(self.st.chunks("d2")[0]["text"], "B")

    def test_cosine_basics(self):
        self.assertAlmostEqual(ss.cosine([1, 0], [1, 0]), 1.0)
        self.assertAlmostEqual(ss.cosine([1, 0], [0, 1]), 0.0)
        self.assertEqual(ss.cosine([], [1]), 0.0)

    def test_embed_failure_does_not_raise(self):
        """Ollama 不可达时：块照样落库，只是没有向量（检索降级）。"""
        old = ss.embed_texts
        ss.embed_texts = lambda texts: (_ for _ in ()).throw(RuntimeError("no ollama"))
        try:
            stat = self.st.replace_db("d", [self._chunk("table", "t", "t", "表 t")],
                                      do_embed=True)
        finally:
            ss.embed_texts = old
        self.assertEqual(stat["inserted"], 1)
        self.assertIn("ollama", stat["embed_error"].lower())
        self.assertEqual(self.st.stats("d")[0]["no_vec"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
