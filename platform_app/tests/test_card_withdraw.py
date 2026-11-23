# -*- coding: utf-8 -*-
"""撤回知识卡的单测（离线，不调 LLM、不连 Ollama）。

锁住 2026-11-23 定下的语义：
  1. 撤回 = 删向量块 + 沉淀置失效 + 消费原变更流水，不是"写回旧 SQL"；
  2. 删块失败时什么都不改（不允许"卡还生效、SQL 已失效"的漂移）；
  3. 只有 confirmed 能撤回；重复撤回是拒绝，不是静默成功；
  4. 撤回后原来那笔 approve 不能再被 rollback 复活。

同时覆盖 SchemaStore.delete 新增的 headings 过滤（空列表必须删 0 行，
不能退化成删全库）。
"""
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from platform_app import learning as learnmod  # noqa: E402
from platform_app import qcache  # noqa: E402
from platform_app import store as storemod  # noqa: E402
from pluginlib import schema_store as schemamod  # noqa: E402


class CardWithdrawTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="card_withdraw_")
        self._env_backup = {k: os.environ.get(k) for k in
                            ("SCHEMA_DB_PATH", "KB_DB_PATH")}
        self.schema_path = os.path.join(self.tmp, "kb.sqlite")
        # withdraw_card 不传 schema_store 时按这个变量新建，必须在调用前设置
        os.environ["SCHEMA_DB_PATH"] = self.schema_path

        self.store = storemod.Store(os.path.join(self.tmp, "p.db"))
        self.cache = qcache.QueryCache(self.store)
        self.pid = self.cache.harvest(
            "上个月销售额", "excel_import", "SELECT 1 AS a LIMIT 100",
            verified=False, creator="u_boss", scope="boss")
        self.store.mark_pattern_stale(self.pid)
        self.card = self.store.learning_start(
            "s1", "excel_import", "上个月销售额", "SELECT 1 AS a LIMIT 100",
            "metric", {"pattern_id": self.pid}, "u_boss")
        # 审批：转正 + 写流水（与 _learning_approve 的 _promote 同一条路）
        new_sql = "SELECT 2 AS a LIMIT 100"
        self.apply_res = self.store.apply_pattern_change(
            self.pid, new_sql, qcache.sql_fingerprint(new_sql), "approve",
            "batch_w1", self.card, "u_boss")
        self.store.learning_update(self.card, status="confirmed", text="规则文本")
        self.schema = schemamod.SchemaStore(self.schema_path)

    def tearDown(self):
        try:
            self.schema.close()
        except Exception:  # noqa: BLE001
            pass
        self.store.close()
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------- helpers ----------------
    def _chunks(self):
        rows = self.schema._conn.execute(
            "SELECT heading FROM schema_chunk WHERE db_name=?",
            ("excel_import",)).fetchall()
        return sorted(r["heading"] for r in rows)

    def _seed_chunks(self):
        self.schema.upsert("excel_import", [
            {"kind": "metric", "heading": "card:%d" % self.card,
             "text": "规则文本", "table_name": ""},
            {"kind": "table", "heading": "table:04_fact_order",
             "text": "订单表结构", "table_name": "04_fact_order"},
        ], do_embed=False)

    def _withdraw(self, **kw):
        return learnmod.withdraw_card(
            self.store, self.store.learning_get(self.card),
            actor="u_boss", schema_store=self.schema, **kw)

    # ---------------- cases ----------------
    def test_withdraw_removes_chunk_and_stales_patterns(self):
        self._seed_chunks()
        # confirmed 卡必须出现在撤回入口的数据源里（GET /api/learning/confirmed）
        self.assertIn(self.card, [c["id"] for c in self.store.learning_confirmed()])
        out = self._withdraw(reason="规则口径写错了")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["chunks_deleted"], 1)
        self.assertEqual(out["patterns"], [self.pid])
        # 撤回后从"可撤回列表"消失，不能再被二次撤回
        self.assertNotIn(self.card, [c["id"] for c in self.store.learning_confirmed()])
        # 只删这张卡的块，表结构块必须留着
        self.assertEqual(self._chunks(), ["table:04_fact_order"])

        snap = self.store.get_pattern_snapshot(self.pid)
        self.assertEqual((snap["stale"], snap["verified"]), (1, 0), snap)
        self.assertEqual(snap["version"], 3)   # 转正 +1，撤回 +1

        card = self.store.learning_get(self.card)
        self.assertEqual(card["status"], "withdrawn")

        logs = {r["id"]: r for r in
                self.store.list_pattern_changes(pid=self.pid, limit=20)}
        self.assertEqual(logs[self.apply_res["log_id"]]["reverted"], 1,
                         "原 approve 流水必须被消费，否则还能被回退复活")
        actions = [r["action"] for r in logs.values()]
        self.assertIn("withdraw", actions)

        audits = [a for a in self.store.list_audit(limit=50)
                  if a.get("action") == "withdraw"]
        self.assertTrue(audits and audits[0]["ok"] in (1, True), audits)

    def test_withdraw_rejects_non_confirmed_and_repeats(self):
        pending = self.store.learning_start(
            "s1", "excel_import", "别的问句", "SELECT 3 AS a LIMIT 100",
            "rule", {}, "u_boss")
        out = learnmod.withdraw_card(
            self.store, self.store.learning_get(pending),
            actor="u_boss", schema_store=self.schema)
        self.assertFalse(out["ok"])
        self.assertIn("confirmed", out["error"])

        self._seed_chunks()
        self.assertTrue(self._withdraw()["ok"])
        again = self._withdraw()
        self.assertFalse(again["ok"])
        self.assertIn("withdrawn", again["error"])
        # 重复撤回不能再改状态或流水
        logs = self.store.list_pattern_changes(pid=self.pid, limit=20)
        self.assertEqual(len([r for r in logs if r["action"] == "withdraw"]), 1)

    def test_chunk_delete_failure_leaves_everything_untouched(self):
        """删块失败必须中止：卡、沉淀、流水都不动，返回失败而不是成功。"""
        self._seed_chunks()

        def boom(*a, **k):
            raise RuntimeError("ollama/sqlite down")

        orig = schemamod.SchemaStore.delete
        schemamod.SchemaStore.delete = boom
        try:
            out = self._withdraw()
        finally:
            schemamod.SchemaStore.delete = orig
        self.assertFalse(out["ok"])
        self.assertIn("知识库不可用", out["error"])

        snap = self.store.get_pattern_snapshot(self.pid)
        self.assertEqual((snap["stale"], snap["verified"]), (0, 1), snap)
        self.assertEqual(self.store.learning_get(self.card)["status"], "confirmed")
        log = {r["id"]: r for r in self.store.list_pattern_changes(pid=self.pid)}
        self.assertEqual(log[self.apply_res["log_id"]]["reverted"], 0)

    def test_rollback_after_withdraw_is_already_reverted(self):
        """撤回后原 approve 不能被回退：否则会把旧 SQL 恢复成 verified=1。"""
        self._seed_chunks()
        self.assertTrue(self._withdraw()["ok"])
        out = self.store.revert_pattern_change(self.apply_res["log_id"], "u_boss")
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "already_reverted")
        snap = self.store.get_pattern_snapshot(self.pid)
        self.assertEqual((snap["stale"], snap["verified"]), (1, 0), snap)

    def test_withdraw_tolerates_pattern_already_deleted(self):
        """pattern 已被 retire/prune 删掉时，只消费流水、不报错。"""
        self._seed_chunks()
        self.store.delete_patterns([self.pid])
        out = self._withdraw()
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["patterns"], [])
        self.assertEqual(self.store.learning_get(self.card)["status"], "withdrawn")


class SchemaDeleteHeadingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="schema_del_")
        self.st = schemamod.SchemaStore(os.path.join(self.tmp, "kb.sqlite"))
        self.st.upsert("db1", [
            {"kind": "metric", "heading": "card:1", "text": "卡1", "table_name": ""},
            {"kind": "rule", "heading": "card:2", "text": "卡2", "table_name": ""},
            {"kind": "table", "heading": "table:t", "text": "表",
             "table_name": "t"},
        ], do_embed=False)

    def tearDown(self):
        self.st.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _heads(self):
        return sorted(r["heading"] for r in self.st._conn.execute(
            "SELECT heading FROM schema_chunk"))

    def test_headings_precise_delete(self):
        self.assertEqual(self.st.delete("db1", headings=["card:1"]), 1)
        self.assertEqual(self._heads(), ["card:2", "table:t"])

    def test_empty_headings_is_noop(self):
        """显式传空 = 什么都不删，绝不能退化成删全库。"""
        self.assertEqual(self.st.delete("db1", headings=[]), 0)
        self.assertEqual(self._heads(), ["card:1", "card:2", "table:t"])

    def test_headings_combine_with_kind_as_and(self):
        """两个过滤条件是 AND：卡1 是 metric，按 rule 删不掉它。"""
        self.assertEqual(self.st.delete("db1", kinds=["rule"],
                                        headings=["card:1"]), 0)
        self.assertEqual(self.st.delete("db1", kinds=["rule"],
                                        headings=["card:1", "card:2"]), 1)
        self.assertEqual(self._heads(), ["card:1", "table:t"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
