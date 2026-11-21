# -*- coding: utf-8 -*-
"""知识库相关度回归：未命中不能把无关文档当内容返回。

用户故事：问「公司迟到几分钟应该没事吗」，知识库只有《员工差旅报销制度》，
应返回“没有相关规定”，不能把 4 条差旅内容列表出来。
"""
import os
import shutil
import tempfile
import unittest

from tests.team.helpers import env, seed_kb


class KbRelevanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="team_kb_rel_")
        cls.kb = os.path.join(cls.tmp, "kb.sqlite")
        cls._env = env(KB_DB_PATH=cls.kb)
        cls._env.__enter__()
        seed_kb(cls.kb, title="员工差旅报销制度",
                parent="## 住宿标准\n一线城市住宿标准每晚不超过 500 元。",
                child="一线城市住宿标准每晚不超过 500 元。")

    @classmethod
    def tearDownClass(cls):
        cls._env.__exit__(None, None, None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_unrelated_question_has_no_hits(self):
        from plugins.kb.kbcore.kbstore import KBStore
        from plugins.kb.kbcore import retriever
        st = KBStore(self.kb)
        self.assertEqual(retriever.search("公司迟到几分钟应该没事吗", st), [])
        self.assertEqual(retriever.search("公司", st), [])
        st.close()

    def test_relevant_question_still_hits(self):
        from plugins.kb.kbcore.kbstore import KBStore
        from plugins.kb.kbcore import retriever
        st = KBStore(self.kb)
        hits = retriever.search("住宿标准是多少", st)
        self.assertTrue(hits)
        self.assertIn("500", hits[0]["parent"])
        st.close()

    def test_plugin_search_unrelated_returns_no_schema(self):
        from plugins.kb import plugin
        r = plugin.run({"mode": "search", "question": "公司迟到几分钟应该没事吗"}, {})
        self.assertFalse(r.get("ok"), r)
        self.assertEqual((r.get("error") or {}).get("code"), "NO_SCHEMA_FOUND")
        self.assertFalse((r.get("data") or {}).get("hits"))

    def test_plugin_search_relevant_returns_refs(self):
        from plugins.kb import plugin
        r = plugin.run({"mode": "search", "question": "住宿标准是多少"}, {})
        self.assertTrue(r.get("ok"), r)
        self.assertTrue((r.get("data") or {}).get("refs"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
