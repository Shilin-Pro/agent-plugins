# -*- coding: utf-8 -*-
"""执行前预校验：表名、别名、列名。

为什么单独测
------------
这三道检查是「把 MySQL 报错提前变成模型能看懂的提示」，
但它们最容易犯两种错：
- 漏报：检查形同虚设，错误 SQL 照样打到数据库；
- 误报：把正确 SQL 判错，然后纠错回路把对的改成错的（更糟）。

所以每条规则都要有「该抓的」和「不该抓的」两类用例。
不连库、不调模型，纯字符串 + catalog 文件。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from plugins.nl2s import columns as C  # noqa: E402

CAT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))), "data", "catalog")
DB = "excel_import"
TABLES = ["03_dim_product", "05_fact_order_item", "04_fact_order"]

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def main():
    if not os.path.isdir(os.path.join(CAT, DB)):
        print("找不到 catalog：%s" % os.path.join(CAT, DB))
        return 2

    # ---- 表名校验
    p, d = C.check_tables(
        "SELECT COUNT(*) FROM `excel_import`.`04_fact_order_item`", CAT, DB)
    check("抓到编造的表名", bool(p), d)
    check("提示里给相近表名", "05_fact_order_item" in d, d)

    p, _ = C.check_tables(
        "SELECT COUNT(*) FROM excel_import.05_fact_order_item", CAT, DB)
    check("库名.表名 形式不误报", not p)

    p, _ = C.check_tables(
        "SELECT * FROM (SELECT order_id FROM 04_fact_order) t", CAT, DB)
    check("子查询不误报", not p)

    p, _ = C.check_tables(
        "SELECT a.x FROM 04_fact_order a JOIN 03_dim_product p"
        " ON a.x = p.product_id", CAT, DB)
    check("多表 JOIN 不误报", not p)

    # ---- 别名校验
    p, d = C.check_columns(
        "SELECT COUNT(*) FROM 03_dim_product p WHERE o.stock_qty > 0",
        CAT, DB, TABLES)
    check("抓到未定义别名", bool(p), d)
    check("提示指明别名", "别名 o" in d, d)

    p, _ = C.check_columns(
        "SELECT p.stock_qty FROM 03_dim_product p", CAT, DB, TABLES)
    check("正常别名不误报", not p)

    p, _ = C.check_columns(
        "SELECT t.n FROM (SELECT COUNT(*) n FROM 03_dim_product) t",
        CAT, DB, TABLES)
    check("派生表别名不误报", not p)

    p, _ = C.check_columns(
        "SELECT SUM(a.quantity) AS total FROM 05_fact_order_item a",
        CAT, DB, TABLES)
    check("聚合结果别名不误报", not p)

    p, d = C.check_columns(
        "SELECT p.city FROM 03_dim_product p", CAT, DB, TABLES)
    check("抓错列名", bool(p), d)
    check("提示里给可用列", "product_name" in d, d)

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-40s %s" % ("OK" if ok else "FAIL", name, str(detail)[:70]))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
