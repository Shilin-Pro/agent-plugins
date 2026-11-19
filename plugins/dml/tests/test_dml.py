# -*- coding: utf-8 -*-
"""dml 自动化测试套件：把安全性回归固化下来，以后加模板跑一遍就够。"""
import json, os, sys, unittest

_HERE = os.path.dirname(os.path.abspath(__file__))          # plugins/dml/tests
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(_HERE)))                # agent-plugins/
sys.path.insert(0, ROOT)
sys.path.insert(0, os.environ.get("EXCEL2MYSQL_DIR")
                or os.environ.get("E2S_CORE_DIR")
                or os.path.join(os.path.dirname(ROOT), "excel2mysql"))

from sqlalchemy import text
import excel2mysql as core
from plugins.dml import executor as ex
from plugins.dml.lint import lint_template

REG_PATH = os.path.join(ROOT, "plugins", "dml", "registries", "tasks.json")


class TestLint(unittest.TestCase):
    """模板静态校验。加新模板后重点看这里。"""

    def _base(self):
        return {"sql": "UPDATE `{db}`.`t` SET s = :s WHERE id = :i AND st = :expect_st",
                "params": {"s": {}, "i": {}, "expect_st": {"where": True}},
                "guard": {"require_where": True, "require_state_check": True,
                          "expect_affected": [1]}}

    def test_valid_passes(self):
        errs, _ = lint_template("t", self._base())
        self.assertEqual(errs, [])

    def test_missing_where(self):
        s = self._base(); s["sql"] = "UPDATE `{db}`.`t` SET s = :s"
        errs, _ = lint_template("t", s)
        self.assertTrue(any("WHERE" in e for e in errs))

    def test_forbidden_stmt(self):
        for kw in ("DELETE FROM", "DROP TABLE", "INSERT INTO"):
            s = self._base()
            s["sql"] = "%s `{db}`.`t` WHERE id = :i" % kw
            errs, _ = lint_template("t", s)
            self.assertTrue(errs, kw + " 未被拦截")

    def test_no_optimistic_lock(self):
        s = self._base()
        s["sql"] = "UPDATE `{db}`.`t` SET s = :s WHERE id = :i"
        errs, _ = lint_template("t", s)
        self.assertTrue(any("expect_" in e for e in errs))

    def test_unused_param(self):
        s = self._base(); s["params"]["unused"] = {}
        errs, _ = lint_template("t", s)
        self.assertTrue(any("unused" in e for e in errs))

    def test_undeclared_param(self):
        s = self._base(); del s["params"]["s"]
        errs, _ = lint_template("t", s)
        self.assertTrue(any(":s" in e for e in errs))

    def test_all_shipped_templates_valid(self):
        reg = ex.load_registry(REG_PATH)
        for name, spec in reg["tasks"].items():
            errs, _ = lint_template(name, spec)
            self.assertEqual(errs, [], "%s 不合格: %s" % (name, errs))


class TestParams(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.reg = ex.load_registry(REG_PATH)

    def test_injection_rejected(self):
        spec = self.reg["tasks"]["order_remark_append"]
        with self.assertRaises(ex.DmlError) as cm:
            ex._validate_params(spec, {"order_id": "1 OR 1=1", "remark": "x"})
        self.assertEqual(cm.exception.code, "BAD_PARAMS")

    def test_const_locked(self):
        spec = self.reg["tasks"]["order_ship"]
        with self.assertRaises(ex.DmlError):
            ex._validate_params(spec, {"order_id": 1, "to_status": "cancelled",
                                       "expect_status": "paid"})

    def test_required_missing(self):
        spec = self.reg["tasks"]["order_ship"]
        with self.assertRaises(ex.DmlError):
            ex._validate_params(spec, {"expect_status": "paid"})

    def test_max_len(self):
        spec = self.reg["tasks"]["order_remark_append"]
        with self.assertRaises(ex.DmlError):
            ex._validate_params(spec, {"order_id": 1, "remark": "x" * 500})

    def test_enum(self):
        spec = self.reg["tasks"]["customer_level_set"]
        with self.assertRaises(ex.DmlError):
            ex._validate_params(spec, {"customer_id": 1, "to_level": "黑卡",
                                       "expect_level": "金卡"})


class TestExecute(unittest.TestCase):
    """真实 MySQL：预演 + 写入 + 乐观锁。"""

    @classmethod
    def setUpClass(cls):
        cls.reg = ex.load_registry(REG_PATH)
        cls.e = core.make_engine("excel_import")

    def setUp(self):
        with self.e.begin() as c:
            c.execute(text("DROP TABLE IF EXISTS _dml_test"))
            # 审计表也要在 setUp 清掉：上一个用例可能留下记录，
            # 会让 test_audit_written 的行数断言随执行顺序变化（实测踩过）。
            c.execute(text("DROP TABLE IF EXISTS `excel_import`.`_dml_audit`"))
            c.execute(text("CREATE TABLE _dml_test (id INT PRIMARY KEY, st VARCHAR(20), note VARCHAR(200)) ENGINE=InnoDB"))
            c.execute(text("INSERT INTO _dml_test VALUES (1, 'paid', '')"))
        self.spec = {
            "sql": "UPDATE `{db}`.`_dml_test` SET st = :to_status WHERE id = :order_id AND st = :expect_status",
            "params": {"order_id": {"type": "integer", "required": True},
                       "to_status": {"type": "string", "required": True, "const": "shipped"},
                       "expect_status": {"type": "string", "required": True,
                                         "const": "paid", "where": True}},
            "guard": {"require_where": True, "require_state_check": True,
                      "expect_affected": [1]},
            "audit": {"table": "_dml_audit", "op": "test"}}

    def tearDown(self):
        with self.e.begin() as c:
            c.execute(text("DROP TABLE IF EXISTS _dml_test"))
            c.execute(text("DROP TABLE IF EXISTS `excel_import`.`_dml_audit`"))

    def _p(self, **kw):
        d = {"order_id": 1, "to_status": "shipped", "expect_status": "paid"}
        d.update(kw)
        return d

    def test_dry_run_does_not_write(self):
        r = ex.execute("excel_import", "test", self.spec, self._p(), self.e, dry_run=True)
        self.assertEqual(r["would_affect"], 1)
        with self.e.connect() as c:
            st = c.execute(text("SELECT st FROM _dml_test WHERE id=1")).scalar()
        self.assertEqual(st, "paid")

    def test_real_write(self):
        r = ex.execute("excel_import", "test", self.spec, self._p(), self.e, dry_run=False)
        self.assertEqual(r["affected"], 1)
        with self.e.connect() as c:
            st = c.execute(text("SELECT st FROM _dml_test WHERE id=1")).scalar()
        self.assertEqual(st, "shipped")

    def test_optimistic_lock_blocks_second(self):
        ex.execute("excel_import", "test", self.spec, self._p(), self.e, dry_run=False)
        with self.assertRaises(ex.DmlError) as cm:
            ex.execute("excel_import", "test", self.spec, self._p(), self.e, dry_run=False)
        self.assertEqual(cm.exception.code, "AFFECTED_MISMATCH")
        with self.e.connect() as c:
            st = c.execute(text("SELECT st FROM _dml_test WHERE id=1")).scalar()
        self.assertEqual(st, "shipped")

    def test_wrong_expect_status_blocks(self):
        with self.assertRaises(ex.DmlError):
            ex.execute("excel_import", "test", self.spec,
                       self._p(expect_status=None), self.e, dry_run=False)

    def test_audit_written(self):
        ex.execute("excel_import", "test", self.spec, self._p(), self.e, dry_run=False)
        with self.e.connect() as c:
            n = c.execute(text("SELECT COUNT(*) FROM `excel_import`.`_dml_audit`")).scalar()
        self.assertEqual(n, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)