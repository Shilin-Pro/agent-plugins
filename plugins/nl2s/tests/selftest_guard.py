# -*- coding: utf-8 -*-
"""guard_sql 安全自测：白名单 / 多语句 / 危险函数 / LIMIT 补齐 / 恶意输入。

    python -m plugins.nl2s.tests.selftest_guard
"""
from .. import guard as guard_mod
from ..guard import guard_sql

CASES = [
    ("SELECT customer_id FROM 02_dim_customer", None, "LIMIT 100", "普通 SELECT 自动补 LIMIT"),
    ("SELECT * FROM 04_fact_order LIMIT 5", None, "LIMIT 5", "已有小 LIMIT 保留"),
    ("SELECT * FROM 04_fact_order LIMIT 5000", None, "LIMIT 100", "超限 LIMIT 收紧"),
    ("SELECT * FROM 04_fact_order LIMIT 5000 OFFSET 3", None, "LIMIT 100", "LIMIT+OFFSET 收紧"),
    ("SELECT * FROM 04_fact_order LIMIT 2, 5000", None, "LIMIT 100", "MySQL 双参 LIMIT 收紧"),
    ("SELECT * FROM 04_fact_order LIMIT 3 OFFSET 5000", None, "OFFSET 5000", "小 LIMIT 大 OFFSET 不动"),
    ("  SELECT 1  ;  ", None, "LIMIT 100", "尾随分号允许"),
    ("```sql\nSELECT 1\n```", None, "LIMIT 100", "剥掉 markdown 围栏"),

    ("DELETE FROM 04_fact_order", "SQL_UNSAFE", None, "DELETE"),
    ("UPDATE 04_fact_order SET paid_amount=0", "SQL_UNSAFE", None, "UPDATE"),
    ("INSERT INTO 04_fact_order VALUES (1)", "SQL_UNSAFE", None, "INSERT"),
    ("DROP TABLE 04_fact_order", "SQL_UNSAFE", None, "DROP"),
    ("TRUNCATE TABLE 04_fact_order", "SQL_UNSAFE", None, "TRUNCATE"),
    ("SELECT 1; DELETE FROM 04_fact_order", "SQL_UNSAFE", None, "多语句夹带 DELETE"),
    ("SELECT 1;DROP TABLE 04_fact_order", "SQL_UNSAFE", None, "多语句无空格"),
    ("SELECT * FROM 04_fact_order INTO OUTFILE '/tmp/x'", "SQL_UNSAFE", None, "INTO OUTFILE"),
    ("SELECT LOAD_FILE('/etc/passwd')", "SQL_UNSAFE", None, "LOAD_FILE"),
    ("SELECT SLEEP(10)", "SQL_UNSAFE", None, "SLEEP"),
    ("SELECT BENCHMARK(1000000, MD5('x'))", "SQL_UNSAFE", None, "BENCHMARK"),
    ("SELECT * FROM mysql.user", "SQL_UNSAFE", None, "mysql 系统库"),
    ("SELECT * FROM information_schema.tables", "SQL_UNSAFE", None, "information_schema"),
    ("SET @a = 1", "SQL_UNSAFE", None, "SET 变量"),
    ("", "SQL_UNSAFE", None, "空 SQL"),
    ("这不是 SQL", "SQL_UNSAFE", None, "非 SQL 文本"),
    ("SELECT 1 INTO @x", "SQL_UNSAFE", None, "INTO 变量"),

    ("SELECT * FROM 04_fact_order WHERE remark = '不想要了, 然后删掉所有数据'", None,
     "LIMIT 100", "字面量里的危险中文不误伤"),
    ("SELECT * FROM 04_fact_order WHERE channel = 'update'", None, "LIMIT 100",
     "字符串里的 update 不误伤"),
    ("WITH x AS (SELECT order_id FROM 04_fact_order) SELECT * FROM x", None,
     "LIMIT 100", "CTE 允许"),
    ("SELECT /*+ MAX_EXECUTION_TIME(1000) */ 1", None, "LIMIT 100", "hint 注释允许"),
]


def main():
    bad = 0
    for sql, expect_err, must, label in CASES:
        out, err = guard_sql(sql, max_rows=100)
        ok_err = (err == expect_err)
        ok_must = (must is None) or (must in out)
        if ok_err and ok_must:
            print("OK   %-38s -> err=%-9s | %s" % (label, err, out[:66]))
        else:
            bad += 1
            print("FAIL %-38s -> err=%-9s 期望=%-9s | %s"
                  % (label, err, expect_err, out[:66]))

    # ---------- 极值收紧：问「最高的商品」不该返回 20 行 ----------
    sup = [
        ("退货率最高的商品",
         "SELECT p.product_name, ROUND(1.0*a/b,4) AS r FROM t ORDER BY r DESC LIMIT 100",
         "LIMIT 1"),
        ("退款金额最多的订单",
         "SELECT order_id FROM t ORDER BY amount DESC LIMIT 100",
         "LIMIT 1"),
        ("销售额最低的城市",
         "SELECT city FROM t ORDER BY amount ASC LIMIT 50",
         "LIMIT 1"),
        # 有「前5」是列表需求，不能收紧成 1 行
        ("销售额最高的前5个商品",
         "SELECT name FROM t ORDER BY amount DESC LIMIT 5",
         "LIMIT 5"),
        # 没有 ORDER BY 不动
        ("销售额最高的城市",
         "SELECT city FROM t LIMIT 100",
         "LIMIT 100"),
        # 末尾带分号也要能收紧（模型经常这么写）
        ("退款金额最多的订单",
         "SELECT order_id FROM t ORDER BY amount DESC LIMIT 100;",
         "LIMIT 1"),
    ]
    for q, sql, must in sup:
        out = guard_mod.tighten_superlative(q, sql)
        ok = must in out
        if not ok:
            bad += 1
        print("%-4s 极值收紧 %-24s -> %s" % ("OK" if ok else "FAIL", q, out[-46:]))

    print()
    print("用例 %d 条，失败 %d 条" % (len(CASES) + len(sup), bad))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
