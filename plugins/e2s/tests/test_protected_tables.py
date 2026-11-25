# -*- coding: utf-8 -*-
"""e2s 受保护表：DROP 重建前必须显式 overwrite（审计 P0-1）。

为什么这条值得单独测
--------------------
`03_dim_product` 被三个东西共用：
  1. e2s 导入目标（会 `DROP TABLE IF EXISTS` 再建）
  2. stock-flow 状态机主表（用 ALTER 扩成三态 + stock_qty 语义）
  3. dml 写目标
一次 e2s 重导入 = 库存状态全丢、列退回两态，而且**不报错**——属于不可逆静默事故。
以前的保护只做在网页导入路径（`ack_overwrite`），插件 CLI/直连路径裸奔。

本用例不连 MySQL：把 core 的写库函数换成记录器，只断言"有没有走到 DROP"。
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.e2s import plugin as e2s  # noqa: E402


class FakeCore(object):
    """记录写库调用，绝不真连库。

    需要实现 `_run_impl` 在「保护检查」之前会碰到的全部方法：
    read_excel_robust（解析）→ profile_column / needs_llm_assist（推断类型）。
    """

    def __init__(self):
        self.calls = []

    # ---- 解析（保护检查之前）----
    def read_excel_robust(self, path, _sheet):
        # core 返回的是 SheetInfo 对象（有 .df/.sheet_name 属性），不是 dict
        return [_SheetInfo()]

    def profile_column(self, name, series):
        return _Profile(name)

    def needs_llm_assist(self, profiles):
        return False

    # ---- 写库（保护检查之后）----
    def make_engine(self, *a, **k):
        self.calls.append("make_engine")
        return object()

    def ensure_database(self, *a, **k):
        self.calls.append("ensure_database")

    def drop_and_create(self, engine, db, table, profiles, **k):
        # 2026-11-25 起会带 add_batch=True（水位线），fake 只管记录调用
        self.calls.append("drop_and_create:%s" % table)
        return "CREATE TABLE `%s` (...)" % table

    def coerce_for_mysql(self, df, profiles):
        return df

    def insert_data(self, engine, db, table, df, **k):
        # 2026-11-25 起会带 batch_id/synced_at（水位线打戳）
        self.calls.append("insert_data:%s" % table)
        return len(df)

    def die(self, msg):
        raise SystemExit(msg)


class _FakeDf(object):
    """最小 DataFrame 替身：e2s 只用到 shape / 列名 / 取值。"""

    shape = (1, 3)
    columns = ["product_id", "product_name", "stock_qty"]

    def __len__(self):
        return 1

    def __getitem__(self, k):
        return [1]

    def __iter__(self):
        return iter(self.columns)


class _Profile(object):
    """core.profile_column 返回值替身（e2s 读 .name / .dtype 等属性）。"""

    def __init__(self, name):
        self.name = name
        self.dtype = "string"
        self.type = "string"
        self.samples = []
        self.n_unique = 1
        self.n_unique_count = 1
        self.nullable = False
        self.semantic = "other"


class _SheetInfo(object):
    """core.SheetInfo 替身（e2s 用到 .df / .name / .notes）。"""

    def __init__(self):
        self.name = "Sheet1"
        self.sheet_name = "Sheet1"
        self.df = _FakeDf()
        self.meta = {}
        self.notes = []


class ProtectedTableTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="e2s_protect_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self._old_roots = os.environ.get("E2S_ALLOWED_ROOTS")
        os.environ["E2S_ALLOWED_ROOTS"] = self.tmp
        self.addCleanup(self._restore_env)
        self.csv = os.path.join(self.tmp, "03_dim_product.csv")
        with open(self.csv, "w", encoding="utf-8") as f:
            f.write("product_id,product_name,stock_qty\n1,测试商品,10\n")

    def _restore_env(self):
        if self._old_roots is None:
            os.environ.pop("E2S_ALLOWED_ROOTS", None)
        else:
            os.environ["E2S_ALLOWED_ROOTS"] = self._old_roots
        os.environ.pop("E2S_PROTECTED_TABLES", None)

    def _run(self, **params):
        """跑 e2s 的 _run_impl，core 换成 FakeCore，只观察它有没有 DROP。"""
        fake = FakeCore()
        old_load = e2s._paths.load_core
        e2s._paths.load_core = lambda: fake
        self.addCleanup(lambda: setattr(e2s._paths, "load_core", old_load))
        p = {"path": self.csv, "db": "probe_db", "table": "03_dim_product",
             "mode": "import"}
        p.update(params)
        try:
            env = e2s._run(p, {"dry_run": False, "catalog_dir": self.tmp})
        finally:
            e2s._paths.load_core = old_load
        return env, fake

    # ---------- 保护生效 ----------
    def test_protected_table_blocks_import(self):
        env, fake = self._run()
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "TABLE_PROTECTED", env)
        self.assertIn("03_dim_product", env["error"]["message"])
        self.assertIn("overwrite", env["error"]["hint"])
        self.assertNotIn("drop_and_create:03_dim_product", fake.calls,
                         "被保护的表绝不能走到 DROP")

    def test_default_protects_dim_product(self):
        self.assertIn("03_dim_product", e2s.protected_tables())

    def test_explicit_overwrite_allows(self):
        env, fake = self._run(overwrite=True)
        self.assertTrue(env["ok"], env)
        self.assertIn("drop_and_create:03_dim_product", fake.calls)

    def test_unprotected_table_still_imports(self):
        env, fake = self._run(table="09_fact_review")
        self.assertTrue(env["ok"], env)
        self.assertIn("drop_and_create:09_fact_review", fake.calls)

    # ---------- 配置可覆盖 ----------
    def test_env_can_add_protection(self):
        os.environ["E2S_PROTECTED_TABLES"] = "09_fact_review;08_fact_refund"
        self.assertIn("09_fact_review", e2s.protected_tables())
        env, _fake = self._run(table="09_fact_review")
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "TABLE_PROTECTED")

    def test_env_empty_string_disables_protection(self):
        """配成 none/off 才是显式关闭；空串按"未配置"走默认保护。"""
        os.environ["E2S_PROTECTED_TABLES"] = "none"
        self.assertEqual(e2s.protected_tables(), set())
        env, fake = self._run()
        self.assertTrue(env["ok"], env)
        self.assertIn("drop_and_create:03_dim_product", fake.calls)

    # ---------- inspect 不该受保护影响 ----------
    def test_inspect_mode_unaffected(self):
        env, fake = self._run(mode="inspect")
        self.assertTrue(env["ok"], env)
        self.assertFalse(any(c.startswith("drop_and_create") for c in fake.calls))

    # ---------- 错误码必须登记（否则被降级成 INTERNAL）----------
    def test_error_code_is_registered(self):
        from pluginlib.envelope import ERRORS
        self.assertIn("TABLE_PROTECTED", ERRORS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
