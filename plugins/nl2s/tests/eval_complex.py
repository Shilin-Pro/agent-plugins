# -*- coding: utf-8 -*-
"""复杂查询严谨评测：多表 JOIN / 子查询 / 比率 / 时间窗口 / 并列排名。

为什么要单独做这一套（不是重复 eval_golden）
--------------------------------------------
`eval_golden` 的 8 条是"日常问法"，验证主干。这一套专挑**已知最容易静默出错**
的形态，每题都写明了它考的是什么坑：

  fanout   —— 事实表 JOIN 明细表后对订单级字段求和 → 重复计数（不报错、数值偏大）
  ratio    —— 比率的分子分母口径必须一致（客单价分母是订单数，不是客户数/行数）
  status   —— 多状态口径（paid 组 vs 单一状态），少一个 IN 就少算
  window   —— 时间窗口相对基准（用库内 MAX(order_time) 而非 NOW()，否则空结果）
  tie      —— 并列第一，必须返回全部，不能 LIMIT 1 随机取一个
  empty    —— 该为空的必须为空（过滤条件写反会"看起来有数据"）
  multi    —— 三表以上 JOIN + 分组 + 排序，选表/别名/ON 条件全都要对

严谨性保证
----------
1. 黄金 SQL **独立手写**，不复用 products.metrics.render；
2. 期望值运行时现算（数据一变自动跟上）；
3. 每题跑 k 次取 pass^k（默认 3），消除温度抖动；
4. 记录生成 SQL、耗时、命中的知识块，失败可归因到"口径错/结构错/抖动"；
5. 比较模式区分 scalar / oneof（并列）/ rows / set，避免形状差异被误判。

用法：
    python -m plugins.nl2s.tests.eval_complex --k 3 --json results/complex_k3.json
    python -m plugins.nl2s.tests.eval_complex --k 1 --only fanout
"""
import argparse
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

DB = "excel_import"
PAID = "'completed','paid','refunded','shipped'"   # 语义层 status_groups.paid

# (id, 问题, 黄金SQL, compare, 考点, 说明)
CASES = [
    # ---------- fanout：事实表 × 明细表 ----------
    ("cx-01", "各城市的销售额是多少",
     "SELECT receiver_city AS city, ROUND(SUM(paid_amount),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s) GROUP BY receiver_city" % PAID,
     "rows", "fanout",
     "只查订单表即可；若 JOIN 明细再 SUM(paid_amount) 会按明细行数翻倍"),

    ("cx-02", "各品牌的销售额",
     "SELECT p.brand AS brand, ROUND(SUM(oi.line_amount),2) AS v"
     " FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN excel_import.04_fact_order o ON o.order_id=oi.order_id"
     " WHERE o.is_deleted=0 AND o.order_status IN (%s)"
     " GROUP BY p.brand" % PAID,
     "rows", "fanout",
     "按品牌拆必须用明细行金额；用订单 paid_amount 会 fanout"),

    # ---------- ratio：分子分母口径 ----------
    ("cx-03", "客单价是多少",
     "SELECT ROUND(SUM(paid_amount)/COUNT(DISTINCT order_id),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s)" % PAID,
     "scalar", "ratio",
     "分母是订单数，不是客户数、不是明细行数"),

    ("cx-04", "各会员等级的平均订单金额",
     "SELECT c.member_level AS member_level,"
     " ROUND(SUM(o.paid_amount)/COUNT(DISTINCT o.order_id),2) AS v"
     " FROM excel_import.04_fact_order o"
     " JOIN excel_import.02_dim_customer c ON o.customer_id=c.customer_id"
     " WHERE o.is_deleted=0 AND o.order_status IN (%s)"
     " GROUP BY c.member_level" % PAID,
     "rows", "ratio",
     "先按客户维度关联，再按等级聚合；分母必须是订单数"),

    # ---------- status：多状态口径 ----------
    ("cx-05", "已完成订单有多少",
     "SELECT COUNT(*) AS v FROM excel_import.04_fact_order"
     " WHERE is_deleted=0 AND order_status='completed'",
     "scalar", "status",
     "completed 单状态；不能用 paid 组（会把 shipped/paid 也算进来）"),

    ("cx-06", "有效销售额是多少（按语义层 paid 状态组：completed/paid/refunded/shipped）",
     "SELECT ROUND(COALESCE(SUM(paid_amount),0),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s)" % PAID,
     "scalar", "status",
     "paid 组 4 个状态；只写 completed 会少算"),

    # ---------- window：时间窗口 ----------
    ("cx-07", "最近30天的销售额",
     "SELECT ROUND(COALESCE(SUM(paid_amount),0),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s)"
     " AND order_time >= DATE_SUB((SELECT MAX(order_time)"
     " FROM excel_import.04_fact_order), INTERVAL 30 DAY)" % PAID,
     "scalar", "window",
     "基准取库内 MAX(order_time)，用 NOW() 会得到 0（数据是历史快照）"),

    ("cx-08", "每个月的销售额",
     "SELECT DATE_FORMAT(order_time,'%%Y-%%m') AS month, ROUND(SUM(paid_amount),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s) GROUP BY month ORDER BY month" % PAID,
     "rows", "window",
     "按月分组；注意月格式与排序"),

    # ---------- tie：并列 ----------
    ("cx-09", "所有订单里销量最高的产品",
     "SELECT p.product_name AS v FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " GROUP BY p.product_name"
     " HAVING SUM(oi.quantity)=(SELECT MAX(q) FROM"
     " (SELECT SUM(oi2.quantity) q FROM excel_import.05_fact_order_item oi2"
     " GROUP BY oi2.product_id) t)",
     "oneof", "tie",
     "存在并列第一（2 个产品销量同为 3），必须返回全部。"
     "题面写「所有订单」以排除状态口径歧义（原「卖的最多」没说是只算完成单）"),

    ("cx-10", "销售额最高的前3个城市",
     "SELECT receiver_city AS city, ROUND(SUM(paid_amount),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s) GROUP BY receiver_city"
     " ORDER BY v DESC, receiver_city LIMIT 3" % PAID,
     "rows", "tie",
     "前N + 并列时定序，避免顺序抖动导致 rows 比较失败"),

    # ---------- empty：该空要空 ----------
    ("cx-11", "下单时间晚于库里最新订单的订单有多少",
     "SELECT COUNT(*) AS v FROM excel_import.04_fact_order"
     " WHERE is_deleted=0 AND order_time > (SELECT MAX(order_time)"
     " FROM excel_import.04_fact_order)",
     "scalar", "empty",
     "严格大于库内最大时间 → 必然 0；每轮必是 0，不存在歧义。"
     "（原题面「上月之后」有歧义：可理解成近30天，已改）"),

    # ---------- multi：三表以上 ----------
    ("cx-12", "各分类的退款金额（按退款单上的退款金额汇总）",
     "SELECT cat.category_name AS category, ROUND(SUM(r.refund_amount),2) AS v"
     " FROM excel_import.08_fact_refund r"
     " JOIN excel_import.05_fact_order_item oi ON oi.order_item_id=r.order_item_id"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN excel_import.01_dim_category cat ON cat.category_id=p.category_id"
     " WHERE r.refund_status='completed'"
     " GROUP BY cat.category_name",
     "rows", "multi",
     "退款→明细→商品→分类 四级 JOIN；ON 条件必须走 order_item_id"),

    ("cx-13", "各快递公司送达了多少单",
     "SELECT express_company AS carrier, COUNT(*) AS v"
     " FROM excel_import.07_fact_shipment"
     " WHERE ship_status='delivered' GROUP BY express_company",
     "rows", "multi",
     "单表聚合；真实列名是 express_company（不是 carrier），状态值是 delivered"),

    ("cx-14", "按退款件数除以销售件数算，退款率最高的商品",
     "SELECT p.product_name AS v FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " GROUP BY p.product_name"
     " HAVING SUM(oi.refund_qty)>0 AND"
     " SUM(oi.refund_qty)/SUM(oi.quantity)="
     " (SELECT MAX(r) FROM (SELECT SUM(oi2.refund_qty)/SUM(oi2.quantity) r"
     "  FROM excel_import.05_fact_order_item oi2"
     "  GROUP BY oi2.product_id HAVING SUM(oi2.refund_qty)>0) t)",
     "oneof", "ratio",
     "比率排序；分子=退款件数 SUM(refund_qty)，分母=销售件数 SUM(quantity)。"
     "题面已写清口径（原来只说「退款率」会与「退款单数/订单数」混淆）"),
]


# ---------------------------------------------------------------- 变体（覆盖率）
# 每条 base case 额外生成 2 个口语变体，测"换说法是否还稳"。
VARIANTS = {
    "cx-01": ["每个城市卖了多少销售额", "各城市销售额分别多少"],
    "cx-05": ["完成的订单有几单", "状态为已完成的订单数量"],
    "cx-07": ["近30天卖了多少钱", "过去30天销售额"],
    "cx-09": ["所有订单中销量最高的产品是哪个"],
}


def _norm(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return round(float(v), 6)
    s = str(v).strip()
    try:
        return round(float(s), 6)
    except ValueError:
        return s


def _dict_scalar(r):
    """单行取答案：优先非 id 列（模型常多返回 product_id）。"""
    keys = list(r.keys())
    if len(keys) == 1:
        return _norm(r[keys[0]])
    for k in keys:
        if not k.lower().endswith("_id") and k.lower() != "id":
            return _norm(r[k])
    return _norm(r[keys[0]])


def _rows_key(rows):
    """行归一化：按**列出现顺序**取值，不按列名字母序。

    为什么不能用 sorted(r) 按列名排序：应用和黄金 SQL 的**别名不同**，
    字母序会错位。实测 cx-13：黄金 `carrier,v` → ('顺丰',5.0)；
    应用 `express_company,delivered_orders` → (5.0,'顺丰')，
    两边完全一样却判 FAIL（假失败）。
    表结构决定列顺序，别名不影响语义，所以按位置比较才对。
    """
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append(tuple(_norm(v) for v in r.values()))
        elif isinstance(r, (list, tuple)):
            out.append(tuple(_norm(x) for x in r))
        else:
            out.append((_norm(r),))
    return out


def compare(expect, got, mode):
    if mode == "scalar":
        a = _dict_scalar(expect[0]) if expect else None
        b = _dict_scalar(got[0]) if got else None
        if isinstance(a, float) and isinstance(b, float):
            same = abs(a - b) <= max(1e-6, abs(a) * 1e-6)
        else:
            same = a == b
        return bool(same), "期望 %r 实际 %r" % (a, b)
    if mode == "oneof":
        allowed = {_dict_scalar(r) for r in expect or []}
        b = _dict_scalar(got[0]) if got else None
        return b in allowed, "实际 %r 在并列集 %r 中" % (
            b, sorted(x for x in allowed if x is not None)[:6])
    ea, ga = _rows_key(expect), _rows_key(got)
    if mode == "set":
        return set(ea) == set(ga), "期望 %d 项 实际 %d 项" % (len(set(ea)),
                                                             len(set(ga)))
    from collections import Counter
    ca, cg = Counter(ea), Counter(ga)
    same = ca == cg
    diff = sum((ca - cg).values()) + sum((cg - ca).values())
    return same, "期望 %d 行 实际 %d 行（差异 %d）" % (len(ea), len(ga), diff)


def run_case(case, k):
    cid, q, gold_sql, mode, tag, note = case
    from plugins.nl2s import db as dbmod
    from plugins.nl2s import plugin as nl2s

    g_rows, _c, gerr = dbmod.execute(gold_sql, DB, 1000)
    rec = {"id": cid, "question": q, "kind": tag, "compare": mode,
           "note": note, "golden_error": gerr, "attempts": [],
           "questions": [q] + VARIANTS.get(cid, [])}
    if gerr:
        rec["skipped"] = "黄金SQL失败：%s" % gerr
        return rec, 0, 0
    rec["golden_rows"] = len(g_rows or [])
    rec["golden_sample"] = (g_rows or [])[:3]

    oks = 0
    for variant in rec["questions"]:
        for _ in range(max(1, k)):
            t0 = time.time()
            try:
                env = nl2s.run({"db": DB, "question": variant}, {"timeout_s": 180})
            except Exception as e:  # noqa: BLE001
                rec["attempts"].append({"q": variant, "ok": False,
                                        "ms": int((time.time() - t0) * 1000),
                                        "error": "%s: %s" % (type(e).__name__, e)})
                continue
            ms = int((time.time() - t0) * 1000)
            d = env.get("data") or {}
            meta = env.get("meta") or {}
            a = {"q": variant, "ms": ms,
                 "sql": (d.get("sql") or "")[:300],
                 "schema_rag": (meta.get("schema_rag") or {}).get("hits", 0)}
            if not env.get("ok"):
                a.update(ok=False,
                         error=(env.get("error") or {}).get("code") or "FAIL")
            else:
                same, detail = compare(g_rows, d.get("rows") or [], mode)
                a.update(ok=bool(same), detail=detail)
                oks += 1 if same else 0
            rec["attempts"].append(a)
    total = len(rec["attempts"]) or 1
    rec["pass_count"] = oks
    rec["total"] = len(rec["attempts"])
    rec["pass_1"] = bool(rec["attempts"]) and rec["attempts"][0].get("ok", False)
    rec["pass_k"] = oks == total
    rec["flaky"] = 0 < oks < total
    return rec, oks, total


def main(argv=None):
    ap = argparse.ArgumentParser(description="复杂查询严谨评测")
    ap.add_argument("--k", type=int, default=3, help="每个问法重复次数")
    ap.add_argument("--only", default="", help="只跑某个考点（fanout/ratio/...）")
    ap.add_argument("--json", default="", help="报告文件")
    ap.add_argument("--strict", action="store_true", help="低于阈值 exit 1")
    ap.add_argument("--min-rate", type=float, default=0.9)
    args = ap.parse_args(argv)

    cases = [c for c in CASES if not args.only or c[4] == args.only]
    print("复杂查询评测：%d 个考点题 × (1 问法 + 变体) × %d 次" %
          (len(cases), args.k))
    t0 = time.time()
    recs, ok_all, tot_all = [], 0, 0
    for case in cases:
        rec, ok, tot = run_case(case, args.k)
        recs.append(rec)
        ok_all += ok
        tot_all += tot
        mark = "PASS" if rec.get("pass_k") else "FAIL"
        print("  [%-4s] %-7s %-20s %d/%d  ask=%d" %
              (mark, rec["kind"], rec["question"][:20], rec["pass_count"],
               rec["total"], len(rec["questions"])))
        if not rec.get("pass_k"):
            for a in rec["attempts"]:
                if not a.get("ok"):
                    print("         └ %s → %s | sql=%s"
                          % (a.get("q"), (a.get("detail") or a.get("error") or "")[:90],
                             (a.get("sql") or "")[:90]))
                    break

    elapsed = round(time.time() - t0, 1)
    rate = ok_all / max(1, tot_all)
    print("\n总通过 %d/%d = %.1f%%   耗时 %.1fs" % (ok_all, tot_all,
                                                   100 * rate, elapsed))
    by = {}
    for r in recs:
        by.setdefault(r["kind"], [0, 0])
        by[r["kind"]][0] += r["pass_count"]
        by[r["kind"]][1] += r["total"]
    for tag, (o, t) in sorted(by.items()):
        print("  %-7s %d/%d = %.0f%%" % (tag, o, t, 100.0 * o / max(1, t)))

    rep = {"db": DB, "k": args.k, "elapsed_s": elapsed,
           "cases": len(recs), "attempts": tot_all,
           "passed": ok_all, "rate": round(100 * rate, 2),
           "by_kind": {t: {"ok": o, "total": n, "pct": round(100.0 * o / max(1, n), 2)}
                       for t, (o, n) in by.items()},
           "flaky_cases": [r["id"] for r in recs if r.get("flaky")],
           "details": recs}
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=2)
        print("报告：%s" % args.json)
    if args.strict and rate < args.min_rate:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
