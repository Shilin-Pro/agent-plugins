# -*- coding: utf-8 -*-
"""缓存频次准入 + 归一化计数管线的离线单测（不调 LLM、不连网）。

2026-11-23 拍板：同一问题成功提问 ≥3 次才自动入缓存；计数与「沉淀候选」
共用 usage_log.q_norm 同一份统计（一份计数两个消费者，不是两套机制）。
此前 top_questions 按原文分组——换个问法频次就断，阈值和候选全部失灵。

覆盖四件事：
  1. 阈值准入：前 2 次成功提问 skip(below_threshold)，第 3 次才 stored
  2. 阈值=1 关闭门槛，恢复旧行为（首次成功即入缓存）
  3. 归一化计数按 q_norm 分组、只数 ok=1（失败的提问不算复用）
  4. 沉淀候选与准入同一计数源：2 次露出、已有缓存即消失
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

from tests.team.helpers import env  # noqa: E402

Q = "每个部门有多少人"
SQL = "SELECT 1 AS v LIMIT 100"


class CacheAdmissionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import auth, qcache, server, store as storemod
        cls.server = server
        cls.qcache = qcache
        cls.tmp = tempfile.mkdtemp(prefix="cache_admission_")
        cls._env = env(PLATFORM_DEFAULT_PASSWORD="LearnTurn!2026",
                       PLATFORM_CACHE_ASK_THRESHOLD="3")
        cls._env.__enter__()
        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {"STORE": server.STORE, "CACHE": server.CACHE,
                     "GATE": server.GATE, "LOGIN": server.LOGIN}
        server.STORE = cls.store
        server.CACHE = qcache.QueryCache(cls.store)
        server.GATE = server.gatemod.Gate(cls.store)
        server.LOGIN = auth.LoginThrottle()

    @classmethod
    def tearDownClass(cls):
        cls.server.STORE = cls._orig["STORE"]
        cls.server.CACHE = cls._orig["CACHE"]
        cls.server.GATE = cls._orig["GATE"]
        cls.server.LOGIN = cls._orig["LOGIN"]
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _ask(self, times=1, ok=True):
        """模拟聊天流水的记账顺序：先 log_usage（当前这次已计入），再采集。"""
        for _ in range(times):
            self.store.log_usage({"id": "boss"}, "s1", "nl2s", "-", Q,
                                 ok, "" if ok else "exec_failed", 7000)

    def _harvest_call(self):
        return self.server._harvest_if_good(
            "nl2s", {"db": "excel_import"}, Q,
            {"ok": True, "data": {"sql": SQL}}, {"id": "boss", "role": "boss"})

    def _hit(self):
        pat, _how = self.server.CACHE.lookup(Q, "excel_import", scope="boss")
        return pat

    def test_threshold_admits_on_third_success(self):
        """前 2 次成功提问不入缓存（below_threshold），第 3 次才 stored。"""
        self._ask(2)
        self._harvest_call()
        self.assertIsNone(self._hit(),
                          "2 次 < 阈值 3，不应入缓存")
        self._ask(1)
        self._harvest_call()
        self.assertIsNotNone(self._hit(), "第 3 次成功提问应入缓存")

    def test_threshold_one_disables_gate(self):
        """阈值=1（或 0）关闭门槛：首次成功即入缓存（旧行为）。"""
        old = os.environ.get("PLATFORM_CACHE_ASK_THRESHOLD")
        os.environ["PLATFORM_CACHE_ASK_THRESHOLD"] = "1"
        try:
            self._ask(1)
            self._harvest_call()
            self.assertIsNotNone(self._hit(), "阈值=1 时首次成功就应入缓存")
        finally:
            os.environ["PLATFORM_CACHE_ASK_THRESHOLD"] = old or "3"

    def test_norm_counter_groups_and_counts_ok_only(self):
        """计数按 q_norm 分组；失败提问不算复用。"""
        from platform_app.qcache import normalize_syn
        q1, q2 = "上个月卖的最多的产品", "上个月卖出了什么产品"
        n1, n2 = normalize_syn(q1), normalize_syn(q2)
        self.store.log_usage({"id": "boss"}, "s1", "nl2s", "-", q1, True, "", 100)
        self.store.log_usage({"id": "boss"}, "s1", "nl2s", "-", q1, True, "", 100)
        self.store.log_usage({"id": "boss"}, "s1", "nl2s", "-", q2, True, "", 100)
        self.store.log_usage({"id": "boss"}, "s1", "nl2s", "-", q2, False,
                             "exec_failed", 100)
        expected = 3 if n1 == n2 else 2   # q2 两次：一次成功一次失败
        self.assertEqual(self.store.question_ask_count(n1), expected)
        tops = {t["q_norm"]: t["n"]
                for t in self.store.question_top_norm(days=30, limit=10)}
        self.assertEqual(tops.get(n1), expected, "聚合分组应与单问计数一致")

    def test_candidates_share_counter_and_exclude_cached(self):
        """候选与准入同一计数源：2 次露出、1 次不露、有缓存即消失。"""
        q2 = "每个仓库的库存合计是多少"
        for _ in range(2):
            self.store.log_usage({"id": "boss"}, "s1", "nl2s", "-", q2,
                                 True, "", 8000)
        cands = self.server._kb_candidates(days=30, scope=None)
        hit = [c for c in cands if c.get("question") == q2]
        self.assertTrue(hit, "2 次提问应进候选，实际: %r" % cands[:3])
        self.assertEqual(hit[0].get("count"), 2)

        q1 = "每个渠道的投诉率是多少"
        self.store.log_usage({"id": "boss"}, "s1", "nl2s", "-", q1, True, "", 8000)
        cands = self.server._kb_candidates(days=30, scope=None)
        self.assertFalse([c for c in cands if c.get("question") == q1],
                         "只问 1 次不应进候选")

        self.server.CACHE.harvest(q2, "excel_import", SQL, verified=True,
                                  creator="boss")
        cands = self.server._kb_candidates(days=30, scope=None)
        self.assertFalse([c for c in cands if c.get("question") == q2],
                         "已有缓存的问题应从候选消失")


if __name__ == "__main__":
    unittest.main()
