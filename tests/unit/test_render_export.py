# -*- coding: utf-8 -*-
"""结果渲染与导出的回归。

为什么要单独测这两件事
----------------------
1. 截断声明必须**只有一个来源**。2026-11-24 之前渲染层写死 50 行、
   调用方又补一句"仅展示前 100 行"，同一条回答里 50 与 100 打架，
   用户没法判断到底看没看全。这类 bug 不会报错，只会让人误判数据完整性。
2. 导出的 Excel 必须能被 openpyxl 读回，且"是否截断"写清楚。
   导出是低频但高信任的动作——文件里说"全量"就必须是全量。

全部离线，不连库、不调模型。
"""
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from orchestrator import render as R  # noqa: E402


def _rows(n):
    return [{"city": "c%d" % i, "amt": i} for i in range(1, n + 1)]


def _env(rows, truncated=False, row_limit=None):
    return {"ok": True, "data": {"rows": rows,
                                 "columns": ["city", "amt"],
                                 "sql": "SELECT city, amt FROM t",
                                 "truncated": truncated,
                                 "row_limit": row_limit}}


class TableRenderTest(unittest.TestCase):
    def test_table_cap_equals_declared_cap(self):
        """表格画多少行、声明多少行，必须是同一个数。"""
        rows = _rows(150)
        text = R.render_table(rows, ["city", "amt"])
        data_lines = [ln for ln in text.split("\n")
                      if ln.startswith("|") and "---" not in ln]
        shown = len(data_lines) - 1                      # 减去表头
        self.assertEqual(shown, R.MAX_TABLE_ROWS,
                         "表格实际渲染 %d 行，但上限是 %d" % (shown, R.MAX_TABLE_ROWS))
        self.assertIn("表格展示前 %d 行" % R.MAX_TABLE_ROWS, text)

    def test_no_truncation_note_when_fits(self):
        text = R.render_table(_rows(3), ["city", "amt"])
        self.assertNotIn("表格展示前", text)

    def test_answer_does_not_repeat_two_limits(self):
        """回答里不能出现两个互相矛盾的"前 N 行"。"""
        env = _env(_rows(150), truncated=True, row_limit=100)
        text = R.build_answer("q", "nl2s", env)
        self.assertIn("表格展示前 %d 行" % R.MAX_TABLE_ROWS, text)
        # 查询侧上限只出现在"本次查询最多只取"这一句里
        self.assertIn("本次查询最多只取 100 行", text)
        # 旧文案（把渲染行数说成查询行数）必须消失
        self.assertNotIn("已展示前 50 行", text)

    def test_truncation_points_to_download(self):
        env = _env(_rows(120), truncated=True, row_limit=100)
        text = R.build_answer("q", "nl2s", env)
        self.assertIn("下载 Excel", text)

    def test_single_value_no_table(self):
        env = {"ok": True, "data": {"rows": [{"v": 42}], "columns": ["v"],
                                    "sql": "SELECT 42"}}
        text = R.build_answer("q", "nl2s", env)
        self.assertIn("42", text)
        self.assertNotIn("|", text)


class XlsxBuildTest(unittest.TestCase):
    """导出文件的可用性：能被读回、空值留空、截断写明。"""

    @classmethod
    def setUpClass(cls):
        try:
            import openpyxl  # noqa: F401
        except Exception:  # noqa: BLE001
            raise unittest.SkipTest("没有 openpyxl")

    def _build(self, **kw):
        from platform_app.server import _build_xlsx
        return _build_xlsx(**kw)

    def test_roundtrip(self):
        from decimal import Decimal
        from openpyxl import load_workbook
        rows = [{"city": "深圳", "amt": Decimal("1234.56")},
                {"city": None, "amt": Decimal("0.00")}]
        blob = self._build(rows=rows, cols=["city", "amt"],
                           sql="SELECT 1", db="d", question="q",
                           generated_at="2026-01-01 00:00:00")
        self.assertTrue(blob)
        wb = load_workbook(io.BytesIO(blob))
        self.assertEqual(wb.sheetnames, ["数据", "查询信息"])
        ws = wb["数据"]
        self.assertEqual([c.value for c in ws[1]], ["city", "amt"])
        self.assertEqual(ws.cell(row=2, column=2).value, 1234.56)
        # None 必须留空单元格，不能写成字符串 "None"，否则导出的表没法算
        self.assertIsNone(ws.cell(row=3, column=1).value)
        self.assertEqual(ws.freeze_panes, "A2")

    def test_truncation_written_in_file(self):
        from openpyxl import load_workbook
        blob = self._build(rows=[{"a": 1}], cols=["a"], sql="S", db="d",
                           question="q", truncated=True, row_limit=1000,
                           generated_at="t")
        wb = load_workbook(io.BytesIO(blob))
        info = dict(wb["查询信息"].iter_rows(values_only=True))
        self.assertIn("可能更多", str(info.get("是否被截断")))
        self.assertEqual(info.get("取数上限"), 1000)

    def test_full_result_says_not_truncated(self):
        from openpyxl import load_workbook
        blob = self._build(rows=[{"a": 1}], cols=["a"], sql="S", db="d",
                           question="q", truncated=False, generated_at="t")
        wb = load_workbook(io.BytesIO(blob))
        info = dict(wb["查询信息"].iter_rows(values_only=True))
        self.assertIn("已包含全部", str(info.get("是否被截断")))


class FilenameTest(unittest.TestCase):
    """下载文件名：带标题、去非法字符、限长。

    文件名是"下载后第一眼看到的东西"。只写时间戳的话，一个对话里导出三次
    就是三个 查询结果_20261124_xxx.xlsx，分不清哪份是哪次查询。
    """

    def test_uses_title(self):
        from platform_app.server import _safe_filename
        self.assertEqual(_safe_filename("各城市销售额排行"), "各城市销售额排行")

    def test_strips_path_and_reserved_chars(self):
        from platform_app.server import _safe_filename
        out = _safe_filename('a/b\\c:d*e?f"g<h>i|j')
        for bad in '/\\:*?"<>|':
            self.assertNotIn(bad, out)
        self.assertTrue(out)

    def test_removes_newlines(self):
        from platform_app.server import _safe_filename
        out = _safe_filename("第一行\n第二行\t制表")
        self.assertNotIn("\n", out)
        self.assertNotIn("\t", out)

    def test_length_capped(self):
        from platform_app.server import _safe_filename
        out = _safe_filename("很" * 200)
        self.assertLessEqual(len(out), 48)

    def test_all_illegal_becomes_empty(self):
        """全是被剔除的字符时必须返回空串，由调用方兜底，
        否则会拼出 "_20261124.xlsx" 这种以分隔符开头的怪文件名。"""
        from platform_app.server import _safe_filename
        self.assertEqual(_safe_filename("///***"), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
