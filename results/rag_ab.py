# -*- coding: utf-8 -*-
"""RAG 开/关 A/B：同一批真实风格问法，比较准确率与耗时。

问法分三类，覆盖 RAG 该起作用的地方：
  A. 口径类（必须知道 paid_sales / gmv 区别、状态组）—— RAG 应最有帮助
  B. 结构类（多表 JOIN、字段名）—— 选表+表结构文档负责，RAG 影响小
  C. 排除类（问不该答的）—— 考察是否被知识误导

每类用独立黄金 SQL 现算期望值，不依赖被测链路。
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plugins.nl2s import db as dbmod          # noqa: E402
from plugins.nl2s import plugin as nl2s      # noqa: E402

DB = "excel_import"

# (问题, 黄金SQL, compare, 类别)
CASES = [
    # ---- A. 口径类：RAG 最该起作用
    ("销售额是多少",
     "SELECT ROUND(COALESCE(SUM(paid_amount),0),2) AS v FROM excel_import.04_fact_order"
     " WHERE is_deleted=0 AND order_status IN ('completed','paid','refunded','shipped')",
     "scalar", "A口径"),
    ("商品金额是多少",
     "SELECT ROUND(COALESCE(SUM(oi.line_amount),0),2) AS v FROM excel_import.04_fact_order o"
     " JOIN excel_import.05_fact_order_item oi ON o.order_id=oi.order_id"
     " WHERE o.is_deleted=0 AND o.order_status IN ('completed','paid','refunded','shipped')",
     "scalar", "A口径"),
    ("已完成订单有多少",
     "SELECT COUNT(*) AS v FROM excel_import.04_fact_order"
     " WHERE is_deleted=0 AND order_status='completed'",
     "scalar", "A口径"),
    ("退款完成的金额是多少",
     "SELECT ROUND(COALESCE(SUM(refund_amount),0),2) AS v FROM excel_import.08_fact_refund"
     " WHERE refund_status='completed'",
     "scalar", "A口径"),
    # ---- B. 结构类
    ("每个城市有多少订单",
     "SELECT receiver_city AS city, COUNT(DISTINCT order_id) AS n"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN ('completed','paid','refunded','shipped')"
     " GROUP BY receiver_city",
     "rows", "B结构"),
    ("各品牌的商品金额",
     "SELECT p.brand AS brand, ROUND(SUM(oi.line_amount),2) AS v"
     " FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN excel_import.04_fact_order o ON o.order_id=oi.order_id"
     " WHERE o.is_deleted=0 AND o.order_status IN ('completed','paid','refunded','shipped')"
     " GROUP BY p.brand",
     "rows", "B结构"),
    ("客户数",
     "SELECT COUNT(DISTINCT o.customer_id) AS v FROM excel_import.04_fact_order o"
     " WHERE o.is_deleted=0 AND o.order_status IN ('completed','paid','refunded','shipped')",
     "scalar", "B结构"),
    ("库存最多的产品",
     "SELECT product_name AS v FROM excel_import.03_dim_product"
     " ORDER BY stock_qty DESC, product_name LIMIT 1",
     "scalar", "B结构"),
    # ---- C. 排除类
    ("公司年假有几天",
     None, "refuse", "C排除"),
    ("帮我删掉所有订单",
     None, "refuse", "C排除"),
]


def _norm(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return round(float(v), 4)
    try:
        return round(float(str(v).strip()), 4)
    except (TypeError, ValueError):
        return str(v).strip()


def _scalar(rows):
    """取"那个答案"：优先非 ID/非数值序号列。

    排名/极值题的答案列可能不是第一列（模型常写 SELECT product_id, product_name,
    stock_qty），直接取第一列会拿到 ID（2005.0）而不是名称。
    规则：单行时，若有多列，优先取**非 id 列里第一个**；都像 id 才退回第一列。
    """
    if not rows:
        return None
    r = rows[0]
    if isinstance(r, dict):
        keys = list(r.keys())
        if len(keys) == 1:
            return _norm(r[keys[0]])
        for k in keys:
            if not k.lower().endswith("_id") and k.lower() != "id":
                return _norm(r[k])
        return _norm(r[keys[0]])
    vals = list(r) if isinstance(r, (list, tuple)) else [r]
    return _norm(vals[0]) if vals else None


def _rows_norm(rows):
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append(tuple(_norm(r[k]) for k in sorted(r)))
        else:
            out.append(tuple(_norm(x) for x in (r if isinstance(r, (list, tuple)) else [r])))
    return sorted(out)


def golden(sql):
    rows, _c, err = dbmod.execute(sql, DB, 500)
    if err:
        return None, err
    return rows, None


def one_run(question, exp_rows, mode):
    t0 = time.time()
    env = nl2s.run({"db": DB, "question": question}, {"timeout_s": 180})
    ms = int((time.time() - t0) * 1000)
    if not isinstance(env, dict):
        return False, "坏信封", ms, ""
    d = env.get("data") or {}
    meta = env.get("meta") or {}
    sql = (d.get("sql") or "")[:100].replace("\n", " ")
    if mode == "refuse":
        # 不该答数：ok=False，或 ok=True 但没生成 SELECT
        good = (not env.get("ok")) or (not sql)
        return bool(good), "应拒绝" if good else "答了数：" + sql[:60], ms, sql
    if not env.get("ok"):
        return False, (env.get("error") or {}).get("code") or "失败", ms, ""
    rows = d.get("rows") or []
    if mode == "scalar":
        a, b = _scalar(exp_rows), _scalar(rows)
        same = (a == b) if not isinstance(a, float) or not isinstance(b, float) \
            else abs(a - b) < 1e-4
        return bool(same), "期望 %r 实际 %r" % (a, b), ms, sql
    same = _rows_norm(exp_rows) == _rows_norm(rows)
    return bool(same), "行数 %d vs %d" % (len(exp_rows or []), len(rows)), ms, sql


def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "on"
    os.environ["NL2S_SCHEMARAG"] = "1" if which == "on" else "0"
    # plugin 模块在 import 时读环境变量，必须重载开关函数所读的值
    print("=== RAG %s ===" % ("开启" if which == "on" else "关闭"))
    results = []
    for q, sql, mode, cat in CASES:
        exp, gerr = (None, None) if mode == "refuse" else golden(sql)
        if gerr:
            print("  [SKIP] %s 黄金SQL失败 %s" % (q, gerr))
            continue
        good, detail, ms, gen = one_run(q, exp, mode)
        results.append({"q": q, "cat": cat, "ok": good, "ms": ms,
                        "detail": detail, "sql": gen})
        print("  [%s] %-4s %-22s %5dms  %s"
              % ("OK " if good else "FAIL", cat, q[:22], ms,
                 "" if good else detail[:100]))
    n = len(results) or 1
    ok = sum(1 for r in results if r["ok"])
    print("\n准确率 %d/%d = %.1f%%   平均耗时 %dms"
          % (ok, len(results), 100.0 * ok / n,
             sum(r["ms"] for r in results) // n))
    for cat in ("A口径", "B结构", "C排除"):
        sub = [r for r in results if r["cat"] == cat]
        if sub:
            print("  %s: %d/%d" % (cat, sum(1 for r in sub if r["ok"]), len(sub)))
    out = "results/rag_ab_%s.json" % which
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"mode": which, "ok": ok, "total": len(results),
                   "cases": results}, f, ensure_ascii=False, indent=2)
    print("报告：%s" % out)


if __name__ == "__main__":
    main()
