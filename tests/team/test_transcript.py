# -*- coding: utf-8 -*-
"""会话记录回归：热库轨迹、JSONL 冷存档、导出、脱敏、删除、保留期。

用户故事（对照截图）：
  「最近3个月的销量」失败时，必须能导出 SQL/错误码/纠错次数/模型，
  而不是只留一句“抱歉，这个问题暂时查不了”。
"""
import glob
import json
import os
import shutil
import tempfile
import time
import unittest

from tests.team.helpers import env


class TranscriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import transcript
        from platform_app.store import Store
        cls.transcript = transcript
        cls.tmp = tempfile.mkdtemp(prefix="team_transcript_test_")
        cls._env = env(PLATFORM_TRANSCRIPT_DIR=os.path.join(cls.tmp, "tr"))
        cls._env.__enter__()
        cls.store = Store(os.path.join(cls.tmp, "platform.db"))
        cls.sid = cls.store.create_session("会话记录验收", user_id="u_boss")
        cls.user = {"id": "u_boss", "name": "张总", "dept": "管理层", "role": "boss"}

    @classmethod
    def tearDownClass(cls):
        cls.store.close()
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _ok_out(self):
        return {
            "ok": True, "answer": "共 1 行", "plugin": "nl2s",
            "decision": {"action": "call", "plugin": "nl2s",
                         "params": {"db": "excel_import",
                                    "question": "手机 13800138000 的订单"}},
            "envelope": {"ok": True, "data": {
                "sql": "SELECT * FROM t WHERE phone='13800138000'",
                "row_count": 1, "prompt_chars": 100, "repairs": 0}},
            "sql": "SELECT * FROM t WHERE phone='13800138000'",
            "sql_source": "llm", "llm_hops": 2, "row_count": 1,
        }

    def _err_out(self):
        return {
            "ok": True,
            "answer": "查询失败：订单表没有 o.quantity，自动纠正 1 次后仍失败",
            "plugin": "nl2s",
            "decision": {"action": "call", "plugin": "nl2s",
                         "params": {"db": "excel_import"}},
            "envelope": {"ok": False,
                         "error": {"code": "SQL_FAILED",
                                   "message": "Unknown column 'o.quantity'"},
                         "data": {"sql": "SELECT SUM(o.quantity) FROM 04_fact_order",
                                  "repairs": 1}},
            "llm_hops": 2,
        }

    def test_record_success_and_error(self):
        sid = self.store.create_session("逐轮轨迹", user_id="u_boss")
        t1 = self.transcript.record_turn(
            self.store, sid, self.user, "手机 13800138000 的订单",
            self._ok_out(), trace_id="tr_ok", history_hash_value="h1", elapsed_ms=123)
        t2 = self.transcript.record_turn(
            self.store, sid, self.user, "最近3个月的销量",
            self._err_out(), trace_id="tr_err", history_hash_value="h2", elapsed_ms=5273)
        self.assertEqual(t1["status"], "ok")
        self.assertEqual(t2["status"], "error")
        self.assertEqual(t2["error_code"], "SQL_FAILED")
        self.assertEqual(t2["repair_attempts"], 1)
        self.assertIn("o.quantity", t2["sql_text"])
        self.assertEqual(t2["turn_seq"], 2)
        self.assertTrue(t2["jsonl_path"])

    def test_pii_is_masked(self):
        t = self.transcript.record_turn(
            self.store, self.sid, self.user, "手机 13800138000 的订单",
            self._ok_out(), trace_id="tr_mask")
        self.assertNotIn("13800138000", t["question"])
        self.assertNotIn("13800138000", t["sql_text"])
        md, _ = self.transcript.export_markdown(self.store, self.sid)
        self.assertNotIn("13800138000", md)
        self.assertIn("****", md)

    def test_export_markdown_and_jsonl(self):
        self.transcript.record_turn(
            self.store, self.sid, self.user, "最近3个月的销量",
            self._err_out(), trace_id="tr_export")
        md, fn = self.transcript.export_markdown(self.store, self.sid)
        self.assertTrue(fn.endswith(".md"))
        for token in ("SQL_FAILED", "o.quantity", "最近3个月的销量", "运行轨迹"):
            self.assertIn(token, md)
        js, jn = self.transcript.export_jsonl(self.store, self.sid)
        self.assertTrue(jn.endswith(".jsonl"))
        rows = [json.loads(x) for x in js.strip().splitlines()]
        self.assertTrue(any(r.get("error_code") == "SQL_FAILED" for r in rows))

    def test_jsonl_append_only(self):
        self.transcript.record_turn(
            self.store, self.sid, self.user, "问题A",
            self._ok_out(), trace_id="tr_file_a")
        self.transcript.record_turn(
            self.store, self.sid, self.user, "问题B",
            self._ok_out(), trace_id="tr_file_b")
        files = glob.glob(os.path.join(self.tmp, "tr", "**", "*.jsonl"),
                          recursive=True)
        self.assertTrue(files)
        with open(files[0], encoding="utf-8") as f:
            lines = f.read().strip().splitlines()
        self.assertGreaterEqual(len(lines), 2)
        self.assertIn("event", json.loads(lines[0]))

    def test_prune_removes_old_trace(self):
        old = self.transcript.build_trace(
            self.sid, self.user, "旧问题", self._ok_out(), trace_id="tr_old")
        old["created_at"] = time.time() - 10 * 86400
        self.store.add_turn_trace(old)
        self.store.prune_turn_traces(1)
        self.assertIsNone(self.store.get_turn_trace("tr_old"))

    def test_delete_session_removes_trace_and_file(self):
        sid2 = self.store.create_session("待删除", user_id="u_boss")
        t = self.transcript.record_turn(
            self.store, sid2, self.user, "删除测试",
            self._ok_out(), trace_id="tr_delete")
        self.assertTrue(t["jsonl_path"])
        self.store.delete_session(sid2)
        self.assertEqual(self.store.list_turn_traces(sid2), [])
        self.transcript.delete_session_files(sid2)
        self.assertFalse(os.path.exists(t["jsonl_path"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
