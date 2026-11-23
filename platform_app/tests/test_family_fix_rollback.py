# -*- coding: utf-8 -*-
"""整族 SQL 修复 + 知识沉淀回退的离线单测（不调 LLM、不连网）。

覆盖三件事：
  1. attempt_family_fix 只转正成功条，单条失败/写入异常都被隔离
  2. 快照/log/restore 能把一条 pattern 原样退回，且变更流水可查
  3. 回退的边界：limit 限流、失败条不转正
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from platform_app import learning as learnmod  # noqa: E402
from platform_app import qcache  # noqa: E402
from platform_app import store as storemod  # noqa: E402


class FamilyFixRollbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="family_fix_")
        self.store = storemod.Store(os.path.join(self.tmp, "p.db"))
        self.cache = qcache.QueryCache(self.store)
        self.pids = []
        for i, q in enumerate(["上个月卖的最多的产品", "上个月卖出了什么产品",
                               "最近销量最高的货品"]):
            pid = self.cache.harvest(q, "excel_import",
                                     "SELECT %d AS v LIMIT 100" % i,
                                     verified=False, creator="u_boss", scope="boss")
            self.store.mark_pattern_stale(pid)
            self.pids.append(pid)
        self.orig_fix = learnmod.attempt_fix
        self.patterns = [
            {"id": pid, "question": q, "sql_text": "SELECT %d AS v LIMIT 100" % i}
            for i, (pid, q) in enumerate(zip(
                self.pids, ["上个月卖的最多的产品", "上个月卖出了什么产品",
                            "最近销量最高的货品"]))]

    def tearDown(self):
        learnmod.attempt_fix = self.orig_fix
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_family_fix_only_promotes_verified(self):
        """一条改写成功、一条执行失败、一条写入异常 → 只转正成功那条。"""
        def fake_fix(old_sql, rule, db, chat_fn, execute_fn, max_rows=100):
            # 第 0 条改写成功；第 1 条执行失败；第 2 条改写成功但写入库会抛异常
            if "SELECT 0" in old_sql or "SELECT 2" in old_sql:
                return {"ok": True, "changed": True, "sql": "SELECT 101 AS v",
                        "rows": [{"v": 101}], "row_count": 1, "error": ""}
            return {"ok": False, "changed": False, "sql": "", "rows": [],
                    "row_count": 0, "error": "执行报错：模拟"}
        learnmod.attempt_fix = fake_fix
        applied = []

        def apply(pid, sql):
            if pid == self.pids[2]:
                raise RuntimeError("写入库失败")
            before = self.store.get_pattern_snapshot(pid)
            self.store.set_pattern_sql(pid, sql, qcache.sql_fingerprint(sql),
                                       verified=True)
            self.store.log_pattern_change("b1", 7, pid, "family_fix", "u_boss",
                                          before=before,
                                          after=self.store.get_pattern_snapshot(pid))

        out = learnmod.attempt_family_fix(self.patterns, "按订单数统计",
                                          "excel_import", lambda _: "",
                                          apply_fn=apply)
        self.assertEqual(out["attempted"], 3)
        self.assertEqual(out["fixed"], 1, out)
        self.assertEqual(out["failed"], 2, out)
        # 只有第一条被转正：stale=0 verified=1；其他两条仍 stale=1
        p1 = self.store.get_pattern_snapshot(self.pids[0])
        p2 = self.store.get_pattern_snapshot(self.pids[1])
        self.assertEqual((p1["stale"], p1["verified"]), (0, 1))
        self.assertEqual((p2["stale"], p2["verified"]), (1, 0))
        # 变更流水只记录了成功转正的那条
        self.assertEqual(len(self.store.list_pattern_changes(batch_id="b1")), 1)

    def test_family_fix_limit(self):
        """limit 限流：传 3 条只处理 2 条。"""
        learnmod.attempt_fix = lambda *a, **k: {
            "ok": True, "sql": "SELECT 9", "rows": [], "row_count": 1, "error": ""}
        out = learnmod.attempt_family_fix(self.patterns, "规则", "db",
                                          lambda _: "", limit=2)
        self.assertEqual(out["attempted"], 2)
        self.assertEqual(len(out["details"]), 2)

    def test_snapshot_log_restore(self):
        """快照 → 转正 → 回退：sql/fp/stale/verified 四个字段原样恢复。"""
        pid = self.pids[0]
        before = self.store.get_pattern_snapshot(pid)
        new_sql = "SELECT 42 AS v LIMIT 100"
        self.store.set_pattern_sql(pid, new_sql, qcache.sql_fingerprint(new_sql),
                                   verified=True)
        after = self.store.get_pattern_snapshot(pid)
        self.store.log_pattern_change("b2", 7, pid, "approve", "u_boss",
                                      before=before, after=after)
        log = self.store.list_pattern_changes(batch_id="b2")[0]
        self.assertEqual(log["before_sql"], before["sql_text"])
        self.assertEqual(log["after_sql"], new_sql)
        self.store.restore_pattern(pid, {
            "sql_text": log["before_sql"], "sql_fp": log["before_fp"],
            "verified": log["before_verified"], "stale": log["before_stale"]})
        restored = self.store.get_pattern_snapshot(pid)
        self.assertEqual(restored["sql_text"], before["sql_text"])
        self.assertEqual(restored["sql_fp"], before["sql_fp"])
        self.assertEqual(restored["stale"], before["stale"])
        self.assertEqual(restored["verified"], before["verified"])


class ApplyRevertV2Test(unittest.TestCase):
    """A 批机制测试：唯一写入口（版本 CAS）+ 印记回退。

    这些用例锁的是 2026-11-23 审查里的 4 个缺陷，改实现前先跑红：
      P0-1 幂等靠字符串前缀 → log#1 被 log#12 命中
      P1-2 回退无版本校验 → 覆盖别人后来的审批
      P1-1 "能执行"当成"改对了" → 原样返回也转正
      P0-2 取族用 LIMIT 500 的看板查询 → 超量静默空转
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="apply_v2_")
        self.store = storemod.Store(os.path.join(self.tmp, "p.db"))
        self.cache = qcache.QueryCache(self.store)
        self.pid = self.cache.harvest("上个月销售额", "excel_import",
                                      "SELECT 1 AS a LIMIT 100",
                                      verified=False, creator="u_boss",
                                      scope="boss")
        self.store.mark_pattern_stale(self.pid)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _apply(self, sql, expect=None, batch="b1", action="approve"):
        return self.store.apply_pattern_change(
            self.pid, sql, qcache.sql_fingerprint(sql), action, batch, 7,
            "u_boss", expect_version=expect)

    def test_apply_bumps_version_and_writes_one_log(self):
        res = self._apply("SELECT 2 AS a LIMIT 100")
        snap = self.store.get_pattern_snapshot(self.pid)
        self.assertEqual(snap["version"], 2)
        self.assertEqual((snap["stale"], snap["verified"]), (0, 1))
        logs = self.store.list_pattern_changes(batch_id="b1")
        self.assertEqual(len(logs), 1, logs)
        self.assertEqual((logs[0]["before_version"], logs[0]["after_version"]),
                         (1, 2))
        self.assertEqual(logs[0]["before_sql"], "SELECT 1 AS a LIMIT 100")
        self.assertEqual(logs[0]["after_sql"], "SELECT 2 AS a LIMIT 100")
        self.assertEqual(logs[0]["reverted"], 0)

    def test_apply_conflict_leaves_everything_untouched(self):
        """版本对不上就整体不写：SQL、版本、流水都不该变。"""
        self._apply("SELECT 2 AS a LIMIT 100")
        with self.assertRaises(storemod.PatternConflict):
            self._apply("SELECT 3 AS a LIMIT 100", expect=1)
        snap = self.store.get_pattern_snapshot(self.pid)
        self.assertEqual(snap["sql_text"], "SELECT 2 AS a LIMIT 100")
        self.assertEqual(snap["version"], 2)
        self.assertEqual(len(self.store.list_pattern_changes(batch_id="b1")), 1)

    def test_revert_restores_and_marks(self):
        lid = self._apply("SELECT 2 AS a LIMIT 100")["log_id"]
        out = self.store.revert_pattern_change(lid, "u_boss")
        self.assertTrue(out["ok"], out)
        snap = self.store.get_pattern_snapshot(self.pid)
        self.assertEqual(snap["sql_text"], "SELECT 1 AS a LIMIT 100")
        self.assertEqual(snap["sql_fp"],
                         qcache.sql_fingerprint("SELECT 1 AS a LIMIT 100"))
        self.assertEqual((snap["stale"], snap["verified"]), (1, 0))
        self.assertEqual(snap["version"], 3)
        by_id = {r["id"]: r for r in
                 self.store.list_pattern_changes(pid=self.pid, limit=10)}
        self.assertEqual(by_id[lid]["reverted"], 1)
        self.assertEqual(by_id[lid]["reverts_log_id"], out["log_id"])
        self.assertEqual(by_id[out["log_id"]]["action"], "rollback")
        self.assertEqual(by_id[out["log_id"]]["reverts_log_id"], lid)

    def test_revert_twice_is_skipped_not_error(self):
        lid = self._apply("SELECT 2 AS a LIMIT 100")["log_id"]
        self.assertTrue(self.store.revert_pattern_change(lid, "u_boss")["ok"])
        again = self.store.revert_pattern_change(lid, "u_boss")
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "already_reverted")

    def test_sequential_revert_of_two_batches_both_apply(self):
        """P0-1 回归：编号 log#1 与 log#12，先退 12 再退 1，两条都必须生效。

        旧实现用 detail.startswith("回退 log#1") 判断，
        "回退 log#12" 会被误命中 → 第二条被静默跳过且返回成功。
        """
        lid1 = self._apply("SELECT 2 AS a LIMIT 100", batch="bA")["log_id"]
        for i in range(10):
            self.store.log_pattern_change("filler", 0, 900000 + i, "approve",
                                          "u_boss", before={"sql_text": "x"},
                                          after={"sql_text": "y"})
        lid2 = self._apply("SELECT 3 AS a LIMIT 100", batch="bB")["log_id"]
        self.assertGreaterEqual(lid2 - lid1, 10, (lid1, lid2))
        self.assertTrue(self.store.revert_pattern_change(lid2, "u_boss")["ok"])
        out = self.store.revert_pattern_change(lid1, "u_boss")
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.store.get_pattern_snapshot(self.pid)["sql_text"],
                         "SELECT 1 AS a LIMIT 100")

    def test_revert_conflict_keeps_newer_change(self):
        """P1-2 回归：退旧变更不能覆盖别人后来的审批。"""
        lid_a = self._apply("SELECT 2 AS a LIMIT 100", batch="bA")["log_id"]
        self._apply("SELECT 3 AS a LIMIT 100", batch="bB")
        out = self.store.revert_pattern_change(lid_a, "u_boss")
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "conflict")
        snap = self.store.get_pattern_snapshot(self.pid)
        self.assertEqual(snap["sql_text"], "SELECT 3 AS a LIMIT 100")
        # 冲突时印记必须回滚，否则这条记录永远退不了
        self.assertEqual(
            {r["id"]: r for r in self.store.list_pattern_changes(pid=self.pid)}
            [lid_a]["reverted"], 0)

    def test_family_fix_rejects_unchanged_sql(self):
        """P1-1 回归：改写结果与原 SQL 等价 → 不转正，保持 stale。"""
        patterns = [{"id": self.pid, "question": "上个月销售额",
                     "sql_text": "SELECT 1 AS a LIMIT 100"}]
        orig = learnmod.attempt_fix
        learnmod.attempt_fix = lambda *a, **k: {
            "ok": True, "changed": True, "sql": "SELECT 1 AS a LIMIT 100",
            "rows": [{"a": 1}], "row_count": 1, "error": ""}
        promoted = []
        try:
            out = learnmod.attempt_family_fix(
                patterns, "只算已发货", "excel_import", lambda _m: "",
                apply_fn=lambda pid, sql: promoted.append(pid))
        finally:
            learnmod.attempt_fix = orig
        self.assertEqual(out["noop"], 1, out)
        self.assertEqual(out["fixed"], 0, out)
        self.assertEqual(promoted, [])
        self.assertEqual(self.store.get_pattern_snapshot(self.pid)["stale"], 1)

    def test_get_patterns_by_ids_is_not_capped(self):
        """P0-2 回归：按 id 取不受 LIMIT 500 / hit_count 排序影响。"""
        ids = []
        for i in range(505):
            ids.append(self.cache.harvest(
                "问法%d" % i, "excel_import",
                "SELECT %d AS v LIMIT 100" % (1000 + i),
                verified=False, creator="u_boss", scope="boss"))
        self.assertEqual(len(set(ids)), 505)
        got = self.store.get_patterns_by_ids([ids[0], ids[-1]])
        self.assertEqual(sorted(x["id"] for x in got), sorted([ids[0], ids[-1]]))


class RetireCleanupTest(unittest.TestCase):
    """审批后 stale 清理（learning.retire_unpromoted_patterns）+ 启动 prune。

    2026-11-23 拍板：审批成功（规则卡已进向量库）后，没转正的 stale
    族员是死重——硬删，不等 prune 老化。三类保留见函数 docstring。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="retire_")
        self.store = storemod.Store(os.path.join(self.tmp, "p.db"))
        self.cache = qcache.QueryCache(self.store)
        self.pids = [self.cache.harvest(q, "excel_import",
                                        "SELECT %d AS v LIMIT 100" % i,
                                        verified=False, creator="u", scope="boss")
                     for i, q in enumerate(["问题一", "问题二", "问题三", "问题四"])]
        for pid in self.pids:
            self.store.mark_pattern_stale(pid)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_retire_deletes_unpromoted_leftovers(self):
        """主 pattern 转正 + 1 条族员修成 → 其余 stale 族员（含没尝试到的）删掉。"""
        ev = {"pattern_id": self.pids[0], "suppressed": list(self.pids)}
        fam = {"details": [{"id": self.pids[1], "ok": True},
                           {"id": self.pids[2], "ok": False}]}
        retired = learnmod.retire_unpromoted_patterns(
            self.store, ev, replaced=1, family_fix=fam)
        self.assertEqual(retired, sorted([self.pids[2], self.pids[3]]))
        alive = {p["id"] for p in self.store.get_patterns_by_ids(self.pids)}
        self.assertEqual(alive, {self.pids[0], self.pids[1]})

    def test_retire_skips_on_chunk_err_and_keeps_failed_main(self):
        """chunk_err（规则卡没进库）不删；主 pattern 转正失败也保守保留。"""
        ev = {"pattern_id": self.pids[0], "suppressed": list(self.pids)}
        self.assertEqual(learnmod.retire_unpromoted_patterns(
            self.store, ev, 0, {"details": []}, chunk_err="embedding down"), [])
        self.assertEqual(len(self.store.get_patterns_by_ids(self.pids)), 4)
        retired = learnmod.retire_unpromoted_patterns(
            self.store, ev, replaced=0, family_fix={"details": []},
            main_promote_failed=True)
        self.assertEqual(retired, sorted(self.pids[1:]))
        alive = {p["id"] for p in self.store.get_patterns_by_ids(self.pids)}
        self.assertEqual(alive, {self.pids[0]})

    def test_prune_keeps_pending_refs_and_non_stale(self):
        """prune：待审批卡引用的 stale 保留；到龄无引用的 stale 删；
        非 stale 与未到龄的不动。"""
        old, fresh, alive_pat = self.pids[0], self.pids[1], self.pids[2]
        with self.store._lock, self.store._conn() as c:
            c.execute("UPDATE query_pattern SET stale=0 WHERE id=?", (alive_pat,))
            c.execute("UPDATE query_pattern SET created_at=? WHERE id=?",
                      (time.time() - 91 * 86400, old))
            # fresh 保持 stale、created_at=now（未到龄）
        ev = json.dumps({"suppressed": [old]})
        cid = self.store.learning_start(None, "excel_import", "问题一",
                                        "SELECT 0 AS v LIMIT 100", "metric",
                                        ev, "u_boss")
        self.store.learning_update(cid, status="pending", text="x")
        self.store.prune_stale_patterns(keep_days=90)
        remaining = {p["id"]
                     for p in self.store.get_patterns_by_ids(self.pids)}
        self.assertIn(old, remaining, "被待审批卡引用的 stale 必须保留")
        self.assertIn(fresh, remaining, "未到龄的 stale 不删")
        self.assertIn(alive_pat, remaining, "非 stale 行不删")


if __name__ == "__main__":
    unittest.main(verbosity=2)
