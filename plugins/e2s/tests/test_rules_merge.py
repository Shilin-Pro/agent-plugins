# -*- coding: utf-8 -*-
"""规则合并（_merge_rules）的离线用例。

背景（2026-11-24）：_rules.json 以前是"整份覆盖"，局部导入会把本库既有规则冲掉。
改成"读旧 → 校验引用 → 去重合并"之后，这里钉死四条不变式：
  1. 新规则为空时，旧规则一条不丢；
  2. 引用已不存在的表/列 → 丢弃并记入 dropped；
  3. 正文相同的规则只留一条（id 会重排，不能拿 id 去重）；
  4. 旧规则优先占位，且有上限。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, ROOT)

from plugins.e2s import catalog as C  # noqa: E402


class MergeRulesTest(unittest.TestCase):
    def test_old_kept_when_new_is_empty(self):
        old = [{"id": "r1", "text": "明细用 order_id 关联", "tables": ["t1"],
                "columns": ["t1.c1"]}]
        out, stale = C._merge_rules(old, [], {"t1": {"c1", "c2"}})
        self.assertEqual([r["text"] for r in out], ["明细用 order_id 关联"])
        self.assertEqual(stale, [])

    def test_stale_table_dropped(self):
        old = [{"id": "r1", "text": "旧规则", "tables": ["gone_table"]}]
        out, stale = C._merge_rules(old, [], {"t1": {"c1"}})
        self.assertEqual(out, [])
        self.assertEqual(len(stale), 1)
        self.assertIn("已不存在", stale[0]["why"])

    def test_stale_column_dropped(self):
        old = [{"id": "r1", "text": "引用已删列", "tables": ["t1"],
                "columns": ["t1.removed_col"]}]
        out, stale = C._merge_rules(old, [], {"t1": {"c1"}})
        self.assertEqual(out, [])
        self.assertEqual(len(stale), 1)

    def test_dedupe_by_text_not_id(self):
        a = {"id": "r1", "text": "同一句话", "tables": ["t1"]}
        b = {"id": "r9", "text": "同一句话 ", "tables": ["t1"]}
        out, _ = C._merge_rules([a], [b], {"t1": set()})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "r1")  # 旧的那条赢

    def test_old_first_and_capped(self):
        old = [{"id": "o%d" % i, "text": "old%d" % i, "tables": ["t1"]}
               for i in range(3)]
        new = [{"id": "n%d" % i, "text": "new%d" % i, "tables": ["t1"]}
               for i in range(10)]
        out, _ = C._merge_rules(old, new, {"t1": set()}, limit=8)
        self.assertEqual(len(out), 8)
        self.assertEqual(out[0]["text"], "old0")
        self.assertEqual(out[2]["text"], "old2")
        self.assertEqual(out[3]["text"], "new0")

    def test_rule_without_columns_passes(self):
        old = [{"id": "r1", "text": "只声明表", "tables": ["t1"]}]
        out, _ = C._merge_rules(old, [], {"t1": set()})
        self.assertEqual(len(out), 1)


if __name__ == "__main__":
    unittest.main()