# -*- coding: utf-8 -*-
"""QA 辅助：只读探测 MySQL 黄金值（不输出任何口令/密钥）。"""
import json
import os
import sys

sys.path.insert(0, os.getcwd())
from plugins.nl2s import db as d  # noqa: E402

QUERIES = [
    ("excel_import", "cities",
     "SELECT receiver_city AS city, COUNT(*) AS c FROM 04_fact_order "
     "WHERE is_deleted=0 GROUP BY receiver_city ORDER BY receiver_city"),
    ("excel_import", "cities_paid_metric_expect",
     "SELECT receiver_city AS city, COUNT(DISTINCT order_id) AS c FROM 04_fact_order "
     "WHERE is_deleted=0 AND order_status IN ('completed','shipped','refunded') "
     "GROUP BY receiver_city ORDER BY c DESC"),
    ("excel_import", "orders_3001_4001",
     "SELECT order_id, order_no, order_status, is_deleted, remark FROM 04_fact_order "
     "WHERE order_id IN (3001,4001)"),
    ("excel_import", "order_by_no_so202601050001",
     "SELECT order_id, order_no, order_status FROM 04_fact_order "
     "WHERE order_no = 'SO202601050001'"),
    ("demo_aftersale", "ticket_count", "SELECT COUNT(*) AS c FROM 03_fact_ticket"),
    ("excel_import", "top5_products",
     "SELECT t.product_id, p.product_name, ROUND(SUM(t.quantity*t.unit_price),2) AS amt "
     "FROM 05_fact_order_item t LEFT JOIN 03_dim_product p ON p.product_id=t.product_id "
     "GROUP BY t.product_id,p.product_name ORDER BY amt DESC LIMIT 5"),
    ("excel_import", "remark_of_3001_before", "SELECT remark FROM 04_fact_order WHERE order_id=3001"),
    ("excel_import", "paid_sales_total",
     "SELECT ROUND(SUM(paid_amount),2) AS total FROM 04_fact_order "
     "WHERE is_deleted=0 AND order_status IN ('completed','shipped','refunded')"),
]


def main():
    out = {}
    for db, name, sql in QUERIES:
        try:
            rows, cols, err = d.execute(sql, db, 20)
            out[name] = [dict(r) for r in rows]
            print("[%s] %s" % (db, name))
            for r in rows[:10]:
                print("   ", json.dumps(dict(r), ensure_ascii=False, default=str))
        except Exception as e:  # noqa: BLE001
            out[name] = {"error": "%s: %s" % (type(e).__name__, e)}
            print("[%s] %s ERROR %s: %s" % (db, name, type(e).__name__, e))
    with open("results/audit/20261121/qa-artifacts/golden_values.json", "w",
              encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=str)
    print("saved golden_values.json")


if __name__ == "__main__":
    main()
