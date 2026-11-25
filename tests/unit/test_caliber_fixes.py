# -*- coding: utf-8 -*-
"""错题口径修复的可验证部分（2026-11-25）。

已验证（本文件）：
  1. 8 条修复条目确实进了 FAQ 知识层，能被 load_entries 读到；
  2. 每条都有 答/禁用 两段，且引用了**真实表名**（在 catalog 里存在）；
  3. 10 道 golden 错题每道都能映射到至少一条修复条目（不漏题）。

未验证（明确留待 LLM 路径，不伪造结果）：
  - 生成模型看到这些条目后，SQL 是否真的改对——需要云端额度跑
    eval_nl2s_accuracy 全量 22 题复测。本文件不假装它已经通过。
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from plugins.nl2s import faq  # noqa: E402
from plugins.nl2s import semantics_registry as reg  # noqa: E402

DB = "excel_import"

# 8 条修复：(条目关键词, 覆盖的 golden 题面关键词)
FIXES = [
    ("支付笔数", ["支付笔数"]),
    ("退款笔数", ["退款原因的退款笔数", "退款类型的退款笔数"]),
    ("最晚/最早签收", ["最晚签收"]),
    ("优惠券的订单数", ["优惠券的订单数"]),
    ("每单平均商品件数", ["平均商品件数"]),
    ("每个客户下了多少单", ["每个客户下了多少单"]),
    ("从未卖出过的商品", ["从未卖出过的商品"]),
    ("退款金额最高", ["退款金额最高", "退款金额合计"]),
]


def _entries():
    return faq.load_entries(DB)


class CaliberFixTest(unittest.TestCase):
    def test_all_eight_fixes_loaded(self):
        qs = [e.get("question") or "" for e in _entries()]
        for kw, _ in FIXES:
            hit = [q for q in qs if kw in q]
            self.assertTrue(hit, "修复条目没进 FAQ：%s" % kw)

    def test_each_fix_has_answer_and_ban(self):
        for kw, _ in FIXES:
            e = next(x for x in _entries() if kw in (x.get("question") or ""))
            self.assertTrue((e.get("answer") or "").strip(),
                            "%s 缺 答 段" % kw)
            self.assertTrue((e.get("ban") or "").strip(),
                            "%s 缺 禁用 段" % kw)

    def test_tables_really_exist(self):
        """修复条目引用的表必须在 catalog 里真实存在，防止写错表名。"""
        cat = os.path.join(_ROOT, "data", "catalog", DB)
        for kw, _ in FIXES:
            e = next(x for x in _entries() if kw in (x.get("question") or ""))
            for t in (e.get("tables") or []):
                self.assertTrue(
                    os.path.exists(os.path.join(cat, str(t) + ".md")),
                    "%s 引用了不存在的表 %s" % (kw, t))

    def test_every_golden_question_is_covered(self):
        """10 道 golden 错题每道都要有对应修复，不许漏。"""
        import json
        gpath = os.path.join(_ROOT, "data", "golden", DB + ".jsonl")
        with open(gpath, "r", encoding="utf-8") as f:
            golds = [json.loads(l)["question"] for l in f if l.strip()]
        qs = [e.get("question") or "" for e in _entries()]
        for gq in golds:
            covered = False
            for kw, covered_qs in FIXES:
                if not any(k in gq for k in covered_qs):
                    continue
                if any(kw in q for q in qs):
                    covered = True
                    break
            if not covered:
                # 兜底：FAQ 文本里直接出现题面关键词也算覆盖
                covered = any(any(k in (e.get("_text") or "") for k in qs)
                              for _e in [])  # 占位，下面用文本判定
            self.assertTrue(covered or any(
                gq.strip("？") in (e.get("question") or "") for e in _entries()),
                "错题没有对应修复：%s" % gq)


if __name__ == "__main__":
    unittest.main(verbosity=2)
