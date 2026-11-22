# -*- coding: utf-8 -*-
"""业务红线固定注入 + 本库专属规则同步（离线）。

为什么要测这三件事
------------------
1. **固定注入**：以前红线只走 glossary 检索通道，靠"词条字面命中"。
   实测「各品牌的销售额」能命中，「各个品牌卖出去多少钱」一个词都不匹配
   → 红线丢失 → 模型用 quantity*unit_price 硬凑，数值错但不报错。
   红线是硬约束，必须每次都在。
2. **通用红线不许带业务字段名**：原文写死过 `line_amount`（excel_import 的列），
   换库就成了"引用不存在的列"。通用规则只讲原理。
3. **e2s 专属规则要同步**：e2s 导入时生成 `_rules.json`（两道 LLM 关 + 引用核对），
   这些是"本库特有"的知识，必须进固定注入；但引用测试残留表的规则要挡掉。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s import redlines as R  # noqa: E402

SEM = {
    "db": "t_db",
    "status_groups": {"paid": ["completed", "paid"], "refund_done": ["done"]},
    "metrics": [
        {"key": "paid_sales", "filters": ["o.is_deleted = 0",
                                          "o.order_status IN {status:paid}"]},
        {"key": "refund_amount", "filters": ["r.refund_status IN {status:refund_done}"]},
    ],
}

RULES = {"db": "t_db", "kept": [
    {"id": "r1", "text": "统计订单时排除 is_deleted=1", "tables": ["04_fact_order"]},
    {"id": "r2", "text": "退款金额用 refund_amount", "tables": ["08_fact_refund"]},
    {"id": "r3", "text": "t1_header_noise 禁止参与指标", "tables": ["t1_header_noise"]},
], "dropped": []}


class RedlineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="redline_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.sem_dir = os.path.join(self.tmp, "semantics")
        self.cat_dir = os.path.join(self.tmp, "catalog")
        os.makedirs(self.sem_dir, exist_ok=True)
        os.makedirs(os.path.join(self.cat_dir, "t_db"), exist_ok=True)
        with open(os.path.join(self.sem_dir, "t_db.json"), "w",
                  encoding="utf-8") as f:
            json.dump(SEM, f, ensure_ascii=False)
        with open(os.path.join(self.cat_dir, "t_db", "_rules.json"), "w",
                  encoding="utf-8") as f:
            json.dump(RULES, f, ensure_ascii=False)
        self._old = os.environ.get("NL2S_REDLINE_BUDGET")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("NL2S_REDLINE_BUDGET", None)
        else:
            os.environ["NL2S_REDLINE_BUDGET"] = self._old

    def _build(self, db="t_db"):
        return R.build(db, semantics_dir=self.sem_dir, catalog_dir=self.cat_dir)

    # ---------- 固定注入 ----------
    def test_redlines_always_present(self):
        """不依赖任何检索命中：build 直接产出通用红线。"""
        text, meta = self._build("no_sem_db")
        self.assertTrue(text, "没有语义层也必须给通用红线")
        self.assertIn("聚合别跨粒度", text)
        self.assertEqual(meta["status_groups"], 0)

    def test_general_redlines_have_no_business_fields(self):
        """通用红线不许写死某个库的列名（换库即失效）。"""
        for line in R.GENERAL_REDLINES:
            for bad in ("line_amount", "paid_amount", "order_status",
                        "refund_amount", "product_id"):
                self.assertNotIn(bad, line,
                                 "通用红线不该出现业务字段 %s：%s" % (bad, line))

    # ---------- 本库专属规则同步 ----------
    def test_db_rules_are_injected(self):
        text, meta = self._build()
        self.assertEqual(meta["db_rules"], 2, "两条合法规则应进红线")
        self.assertIn("统计订单时排除 is_deleted=1", text)
        self.assertIn("退款金额用 refund_amount", text)

    def test_residue_table_rules_dropped(self):
        """引用测试残留表的规则绝不能进 prompt。"""
        text, meta = self._build()
        self.assertNotIn("t1_header_noise", text)

    def test_missing_rules_file_is_safe(self):
        os.remove(os.path.join(self.cat_dir, "t_db", "_rules.json"))
        text, meta = self._build()
        self.assertEqual(meta["db_rules"], 0)
        self.assertTrue(text, "规则文件缺失也要给通用红线")

    def test_corrupt_rules_file_is_safe(self):
        with open(os.path.join(self.cat_dir, "t_db", "_rules.json"), "w",
                  encoding="utf-8") as f:
            f.write("{not json")
        text, meta = self._build()
        self.assertEqual(meta["db_rules"], 0)
        self.assertTrue(text)

    # ---------- 状态组 ----------
    def test_status_groups_use_real_columns(self):
        """状态组要能反推列名（从 metrics 的 {status:x} 占位符）。"""
        text, _ = self._build()
        self.assertIn("order_status", text)
        self.assertIn("refund_status", text)
        self.assertIn("'completed'", text)

    # ---------- 预算 ----------
    def test_budget_truncation_keeps_general_first(self):
        """预算紧张时优先保留通用红线，先丢本库专属规则。

        说明：单条通用红线约 95~150 字，所以预算取 320（够放 1~2 条通用
        + 状态组前缀），而不是 120——那连一条完整规则都放不下，
        断言就没有意义了。
        """
        os.environ["NL2S_REDLINE_BUDGET"] = "320"
        text, meta = self._build()
        self.assertLessEqual(len(text), 320)
        self.assertTrue(meta["truncated"])
        self.assertIn("聚合别跨粒度", text, "截断应先丢专属规则，通用红线优先保留")
        self.assertEqual(meta["db_rules"], 0, "专属规则应先被丢弃")

    def test_budget_zero_disables(self):
        os.environ["NL2S_REDLINE_BUDGET"] = "0"
        text, meta = self._build()
        self.assertEqual(text, "")
        self.assertEqual(meta["chars"], 0)

    # ---------- 注入位置 ----------
    def test_inject_before_table_section(self):
        prompt = "规则若干\n\n表结构（第一个是主表）：\n<<<表：a>>>"
        out, meta = R.inject(prompt, "t_db", semantics_dir=self.sem_dir,
                             catalog_dir=self.cat_dir)
        self.assertIn("业务红线", out)
        self.assertLess(out.index("业务红线"), out.index("表结构（"),
                        "红线必须在表结构之前，否则被长表格淹没")

    def test_inject_without_marker_appends(self):
        out, _ = R.inject("只有规则没有表", "t_db", semantics_dir=self.sem_dir,
                          catalog_dir=self.cat_dir)
        self.assertIn("业务红线", out)


class RealCatalogTest(unittest.TestCase):
    """在真实 catalog 上冒烟：确认 excel_import 的红线可用。"""

    def test_real_excel_import_has_rules(self):
        text, meta = R.build("excel_import")
        if meta["db_rules"] == 0:
            self.skipTest("真实库还没有 _rules.json（未跑过规则生成）")
        self.assertGreater(meta["chars"], 300)
        self.assertGreaterEqual(meta["status_groups"], 3)
        self.assertNotIn("t1_header_noise", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
