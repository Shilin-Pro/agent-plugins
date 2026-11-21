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

    def test_integer_rejects_float_and_bool(self):
        """审计 P0 #4：3001.9 / True 不能被 int() 静默截断成 3001 / 1。"""
        spec = self.reg["tasks"]["order_ship"]
        base = {"to_status": "shipped", "expect_status": "paid"}
        for bad in (3001.9, True, "3001.9", "abc"):
            with self.assertRaises(ex.DmlError, msg="未拦截 %r" % (bad,)) as cm:
                ex._validate_params(spec, dict(base, order_id=bad))
            self.assertEqual(cm.exception.code, "BAD_PARAMS", bad)
        # 合法整数 / 整型浮点 / 纯数字字符串仍接受
        for good in (3001, 3001.0, "3001", "-5"):
            clean = ex._validate_params(spec, dict(base, order_id=good))
            self.assertEqual(clean["order_id"], int(float(good)), good)


class TestDbAllowlist(unittest.TestCase):
    """审计 P0 #4：配置 DML_ALLOWED_DBS 后强制业务库白名单；默认空=不限制。"""

    def setUp(self):
        self._old = os.environ.get("DML_ALLOWED_DBS")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("DML_ALLOWED_DBS", None)
        else:
            os.environ["DML_ALLOWED_DBS"] = self._old

    def test_default_is_unrestricted(self):
        os.environ.pop("DML_ALLOWED_DBS", None)
        self.assertIsNone(ex.allowed_dbs())
        ex.check_db_allowed("any_business_db")
        self.assertTrue(ex._render("UPDATE `{db}`.`t` SET x = 1", "any_business_db"))

    def test_whitelist_blocks_other_dbs(self):
        os.environ["DML_ALLOWED_DBS"] = "excel_import;demo_aftersale"
        ex.check_db_allowed("excel_import")
        ex.check_db_allowed("demo_aftersale")
        for bad in ("demo_after", "mysql", "excel_import_x"):
            with self.assertRaises(ex.DmlError) as cm:
                ex.check_db_allowed(bad)
            self.assertEqual(cm.exception.code, "BAD_PARAMS", bad)
            with self.assertRaises(ex.DmlError):
                ex._render("UPDATE `{db}`.`t` SET x = 1", bad)

    def test_plugin_rejects_db_before_connecting(self):
        from plugins.dml import plugin as dmlplugin
        os.environ["DML_ALLOWED_DBS"] = "excel_import"
        r = dmlplugin.run({"db": "demo_aftersale", "task": "order_ship",
                           "params": {"order_id": 3001, "to_status": "shipped",
                                      "expect_status": "paid"},
                           "dry_run": True}, {})
        self.assertFalse(r.get("ok"), r)
        self.assertEqual(r["error"]["code"], "BAD_PARAMS", r)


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

    def test_product_sell_uses_in_db_stock_guard(self):
        """审计 P0 #5：超卖由库里 stock_qty 判定，去掉外部 min_stock 依赖。"""
        spec = self.reg["tasks"]["product_sell"]
        self.assertNotIn("min_stock", spec["params"])
        self.assertIn("stock_qty >= :sell_qty", spec["sql"])

    def test_product_sell_oversell_preview_is_zero(self):
        """真实库只读预演：sell_qty > stock_qty 时 would_affect 必须是 0。"""
        with self.e.connect() as c:
            row = c.execute(text(
                "SELECT product_id, stock_qty, status FROM `excel_import`.`03_dim_product` "
                "WHERE status = 'on_sale' AND stock_qty > 0 AND stock_qty < 10000 "
                "ORDER BY product_id LIMIT 1")).fetchone()
        if not row:
            self.skipTest("没有可用于预演的 on_sale 商品（不写业务库）")
        pid, stock, status = int(row[0]), int(row[1]), row[2]
        spec = self.reg["tasks"]["product_sell"]
        params = {"product_id": pid, "to_status": "on_sale",
                  "sell_qty": stock + 1, "expect_status": status}
        r = ex.execute("excel_import", "product_sell", spec, params, self.e, dry_run=True)
        self.assertEqual(r["would_affect"], 0, r)          # 修复前：min_stock=0 会 1
        params["sell_qty"] = 1
        r2 = ex.execute("excel_import", "product_sell", spec, params, self.e, dry_run=True)
        self.assertEqual(r2["would_affect"], 1, r2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
