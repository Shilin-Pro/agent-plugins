# -*- coding: utf-8 -*-
"""e2s 增量更新的三类"静默错"回归（2026-11-24 真 MySQL 实测后补）。

本文件锁住三个曾经真实发生、且都不报错的 bug：

  1. **INT vs INTEGER 误判**：`_check_upsert_shape` 原来直接比
     `str(type)`，而 SQLAlchemy inspector 读 MySQL `INT` 列返回
     `INTEGER()`，str 得到 "INTEGER"；core 推断的是 "INT"→
     每次 upsert 都报「类型不一致」，mode=upsert 100% 不可用。
     （原来的单测用字符串 mock 类型，把真实形状掩盖了。）

  2. **计数全错**：`coerce_for_mysql` 的数值列一律过 float，
     `str(1.0)="1.0"` 与库里的 "1" 不等 → 3 改 1 增报成 4 增 0 改，
     重复上传同一份也报 4 增。

  3. **长 ID 被改数**：`part.iloc[ridx]` 会让整行 pandas Series 的
     dtype 提升成 float64（只要同行有金额列），18 位 ID
     902601050000000001 写进库变成 902601050000000000。

跑法：
    python -m plugins.e2s.tests.test_precision_and_key
"""
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, ROOT)
CORE_PATH = os.path.join(os.path.dirname(ROOT), "excel2mysql", "excel2mysql.py")

sys.path.insert(0, ROOT)
from plugins.e2s import plugin as e2s                  # noqa: E402


def _load_core():
    spec = importlib.util.spec_from_file_location("excel2mysql_core", CORE_PATH)
    m = importlib.util.module_from_spec(spec)
    sys.modules["excel2mysql_core"] = m
    spec.loader.exec_module(m)
    return m


class TypeFamilyTest(unittest.TestCase):
    """类型别名归一：同名异写不能当成结构变更。"""

    def test_int_alias_equivalent(self):
        self.assertEqual(e2s._type_family("INTEGER"), e2s._type_family("INT"))
        self.assertEqual(e2s._type_family("INTEGER()"), "INT")
        self.assertEqual(e2s._type_family("INT(11)"), "INT")

    def test_common_aliases(self):
        pairs = [("NUMERIC", "DECIMAL"), ("BOOL", "TINYINT"),
                 ("BOOLEAN", "TINYINT"), ("DOUBLE PRECISION", "DOUBLE"),
                 ("CHARACTER VARYING", "VARCHAR"), ("VARCHAR2", "VARCHAR")]
        for a, b in pairs:
            self.assertEqual(e2s._type_family(a), e2s._type_family(b),
                             "%s 与 %s 应视为同一类型" % (a, b))

    def test_real_change_not_equivalent(self):
        """跨类型仍算变更——归一不能把该拦的也放过。"""
        for a, b in [("TINYINT", "INT"), ("INT", "BIGINT"),
                     ("INT", "VARCHAR(32)"), ("DATE", "DATETIME"),
                     ("DECIMAL", "INT")]:
            self.assertNotEqual(e2s._type_family(a), e2s._type_family(b),
                                "%s 与 %s 不该被判为同一类型" % (a, b))

    def test_length_ignored(self):
        self.assertEqual(e2s._type_family("VARCHAR(32)"),
                         e2s._type_family("VARCHAR(255)"))
        self.assertEqual(e2s._type_family("DECIMAL(10,2)"),
                         e2s._type_family("DECIMAL(18,4)"))

    def test_unsigned_ignored(self):
        self.assertEqual(e2s._type_family("INTEGER UNSIGNED"), "INT")


class ShapeCheckRealTypesTest(unittest.TestCase):
    """用真实 SQLAlchemy 类型对象做 mock——这里才是生产形状。

    老测试传的是字符串 "INT"，与 inspector 的 INTEGER() 不同，
    所以 bug 一直藏着。
    """

    @staticmethod
    def _profile(name, dtype):
        p = mock.Mock()
        p.name, p.dtype = name, dtype
        return p

    def _check(self, db_cols, new_profiles):
        insp = mock.Mock()
        insp.has_table.return_value = True
        insp.get_columns.return_value = db_cols
        with mock.patch("sqlalchemy.inspect", return_value=insp):
            return e2s._check_upsert_shape(
                mock.Mock(), "db", "t", new_profiles)

    def test_integer_type_object_vs_int_string(self):
        """INTEGER() 对象 vs core 的 "INT" —— 曾经 100% 误报。"""
        from sqlalchemy import types
        err = self._check(
            [{"name": "customer_id", "type": types.INTEGER()},
             {"name": "city", "type": types.VARCHAR(32)}],
            [self._profile("customer_id", "INT"),
             self._profile("city", "VARCHAR(32)")])
        self.assertIsNone(err, "INTEGER() 与 INT 是同一类型，不该拒绝")

    def test_bigint_and_decimal_objects(self):
        from sqlalchemy import types
        err = self._check(
            [{"name": "order_id", "type": types.BIGINT()},
             {"name": "amount", "type": types.DECIMAL(12, 2)},
             {"name": "created", "type": types.DATETIME()}],
            [self._profile("order_id", "BIGINT"),
             self._profile("amount", "DECIMAL(18,2)"),
             self._profile("created", "DATETIME")])
        self.assertIsNone(err)

    def test_real_type_change_via_object(self):
        from sqlalchemy import types
        err = self._check(
            [{"name": "customer_id", "type": types.INTEGER()}],
            [self._profile("customer_id", "VARCHAR(64)")])
        self.assertIsNotNone(err)
        self.assertIn("类型不一致", err)


class KeyNormTest(unittest.TestCase):
    """主键归一：数值语义相等，且不丢精度。"""

    def setUp(self):
        self.core = _load_core()

    def test_int_float_string_same(self):
        n = self.core._key_norm
        self.assertEqual(n(1), n(1.0))
        self.assertEqual(n(1), n("1"))
        self.assertEqual(n(" 1 "), "1")

    def test_string_float_key_same_as_int(self):
        """主键列被读成字符串时的 "1.0" 必须与库内 1 归一相同。

        漏测场景（2026-11-24 补）：主键列是文本 dtype 时（长 ID 常见做法），
        值会原样保留成 "1.0"。原实现字符串分支直接 `return s`，
        于是 "1.0" 与库内 INT 1 归一成的 "1" 不相等 → 每行都被判成"新增"。
        实测库内已有 1、2 时写 ["1.0","2.0"] 报 inserted=2 updated=0
        （应为 0/2）：数据写对了、计数全错，监控完全失效。
        """
        n = self.core._key_norm
        self.assertEqual(n("1.0"), n(1))
        self.assertEqual(n("1.00"), n("1"))
        self.assertEqual(n("1.0"), n("1"))
        self.assertEqual(n(" 1.0 "), "1")
        # 小数主键仍必须与整数区分，归一不能把 1.5 也压成 1
        self.assertEqual(n("1.5"), "1.5")
        self.assertNotEqual(n("1.5"), n("1"))

    def test_string_long_id_kept_exact(self):
        """字符串形式的长 ID 归一后仍要精确（不能经过 float）。"""
        n = self.core._key_norm
        self.assertEqual(n("902601050000000001"), "902601050000000001")
        keys = {n(x) for x in ("902601050000000001", "902601050000000002",
                               "902601050000000009")}
        self.assertEqual(len(keys), 3, "字符串长 ID 归一后碰撞了：%s" % keys)

    def test_long_id_no_collision(self):
        """三个不同的 18 位 ID 必须归一成三个不同的键。"""
        n = self.core._key_norm
        ids = [902601050000000001, 902601050000000002, 902601050000000009]
        keys = [n(v) for v in ids]
        self.assertEqual(len(set(keys)), 3, "长 ID 归一后碰撞了：%s" % keys)
        self.assertEqual(keys[0], "902601050000000001")

    def test_decimal_key(self):
        from decimal import Decimal
        n = self.core._key_norm
        self.assertEqual(n(Decimal("2")), n(2))
        self.assertEqual(n(Decimal("2.5")), "2.5")

    def test_null(self):
        self.assertIsNone(self.core._key_norm(None))
        self.assertIsNone(self.core._key_norm(float("nan")))


class CoercePrecisionTest(unittest.TestCase):
    """整型列不许经过 float。"""

    def setUp(self):
        self.core = _load_core()

    def test_bigint_kept_exact(self):
        import pandas as pd
        core = self.core
        df = pd.DataFrame({"order_id": [902601050000000001, 902601050000000002],
                           "amount": [1.5, 2.5]})
        profiles = [core.profile_column(c, df[c]) for c in df.columns]
        out = core.coerce_for_mysql(df, profiles)
        self.assertEqual(out["order_id"].tolist(),
                         [902601050000000001, 902601050000000002])
        self.assertIsInstance(out["order_id"].tolist()[0], int)

    def test_string_id_column(self):
        """字母+数字的订单号被推断成 VARCHAR，必须原样保留。"""
        import pandas as pd
        core = self.core
        df = pd.DataFrame({"order_no": ["SO202601050000000003",
                                        "SO202601050000000004"],
                           "amount": [0.0, 1.0]})
        profiles = [core.profile_column(c, df[c]) for c in df.columns]
        self.assertIn("VARCHAR", profiles[0].dtype.upper())
        out = core.coerce_for_mysql(df, profiles)
        self.assertEqual(out["order_no"].tolist(),
                         ["SO202601050000000003", "SO202601050000000004"])

    def test_pure_digit_string_column_becomes_int(self):
        """纯数字字符串列会被推断成 BIGINT，值仍要精确（不经过 float）。"""
        import pandas as pd
        core = self.core
        df = pd.DataFrame({"order_id": ["902601050000000003"]})
        profiles = [core.profile_column(c, df[c]) for c in df.columns]
        out = core.coerce_for_mysql(df, profiles)
        self.assertEqual(out["order_id"].tolist(), [902601050000000003])

    def test_try_parse_integer(self):
        f = self.core.try_parse_integer
        self.assertEqual(f("902601050000000001"), 902601050000000001)
        self.assertEqual(f("1,234"), 1234)
        self.assertEqual(f("12.0"), 12)
        self.assertIsNone(f("12.5"))      # 小数不静默截断
        self.assertIsNone(f(None))
        self.assertIsNone(f(""))


class RowFetchNoCastTest(unittest.TestCase):
    """insert_data/upsert_data 传出的参数不能是 float 化的 ID。

    这条直接锁"行 Series dtype 提升"那个坑：即使 coerce 正确，
    取行方式写错一样会把 ID 变成 float。
    """

    def setUp(self):
        self.core = _load_core()

    class _ConnCtx:
        def __init__(self, sink):
            self.sink = sink

        def execute(self, clause, params=None):
            if params is not None:
                self.sink.append(params)
            return mock.Mock(fetchall=mock.Mock(return_value=[]),
                             scalar=mock.Mock(return_value=0))

        def commit(self):
            pass

        def rollback(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _engine(self, sink):
        eng = mock.Mock()
        eng.connect.return_value = self._ConnCtx(sink)
        return eng

    def test_insert_params_exact(self):
        import pandas as pd
        core = self.core
        df = pd.DataFrame({"order_id": [902601050000000001],
                           "cust_id": ["902601050000000003"],
                           "amount": [1.5]})
        profiles = [core.profile_column(c, df[c]) for c in df.columns]
        co = core.coerce_for_mysql(df, profiles)
        sink = []
        core.insert_data(self._engine(sink), "db", "t", co)
        flat = [p for batch in sink for p in (batch if isinstance(batch, list) else [batch])]
        ids = [p["order_id"] for p in flat if "order_id" in p]
        self.assertEqual(ids, [902601050000000001],
                         "写库参数里的 ID 被转成 float 了：%r" % (ids,))
        self.assertIsInstance(ids[0], int)


class ReadFillTest(unittest.TestCase):
    """读取层不许"猜"缺失值。

    原来 build_df 里对整个 body 做 `ffill()`，理由是处理合并单元格。
    但真实缺失和合并单元格在数据上一样，全表 ffill 会把每处缺失替换成上一行：
        第 2 行金额缺失 → 变成第 1 行金额
        第 3 行客户缺失 → 变成第 2 行客户
    xlsx / csv 都中招，且不报错。
    """

    @classmethod
    def setUpClass(cls):
        cls.core = _load_core()

    def setUp(self):
        # 2026-11-25：改走 tests/tmp_utils（.tmptests 统一落点）。
        # 之前裸 mkdtemp(prefix="e2s_fill_") 在 tempfile 退化时把 40 个目录撒在仓库根。
        from tests import tmp_utils
        self.tmp = tmp_utils.mkdtemp("e2s_fill_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_values_preserved_xlsx(self):
        import pandas as pd
        p = os.path.join(self.tmp, "plain.xlsx")
        pd.DataFrame({"order_id": ["SO1", "SO2", "SO3"],
                      "customer": ["张三", "李四", None],
                      "amount": [100.0, None, 300.0]}).to_excel(p, index=False)
        df = self.core.read_excel_robust(p)[0].df
        self.assertTrue(pd.isna(df["amount"].tolist()[1]), "第 2 行金额缺失被填掉了")
        self.assertTrue(pd.isna(df["customer"].tolist()[2]), "第 3 行客户缺失被填掉了")
        self.assertEqual(str(df["customer"].tolist()[1]), "李四")

    def test_missing_values_preserved_csv(self):
        import pandas as pd
        p = os.path.join(self.tmp, "plain.csv")
        pd.DataFrame({"order_id": ["SO1", "SO2"],
                      "amount": [100.0, None]}).to_csv(p, index=False,
                                                       encoding="utf-8-sig")
        df = self.core.read_excel_robust(p)[0].df
        self.assertTrue(pd.isna(df["amount"].tolist()[1]),
                        "CSV 没有合并单元格概念，不该做任何填充")

    def test_merged_cells_still_filled(self):
        """真合并区域仍要补全——修 bug 不能把原来的功能修没了。"""
        from openpyxl import Workbook
        p = os.path.join(self.tmp, "merged.xlsx")
        wb = Workbook()
        ws = wb.active
        ws.append(["大区", "城市", "销售额"])
        ws.append(["华南", "深圳", 100])
        ws.append([None, "广州", 200])
        ws.append(["华北", "北京", 300])
        ws.merge_cells("A2:A3")
        wb.save(p)
        df = self.core.read_excel_robust(p)[0].df
        self.assertEqual(df["大区"].tolist(), ["华南", "华南", "华北"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
