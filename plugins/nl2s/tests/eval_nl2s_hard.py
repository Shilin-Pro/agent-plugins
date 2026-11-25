# -*- coding: utf-8 -*-
"""难题集：口径全部写清，但需要多表 JOIN / 窗口 / 嵌套聚合才能做对。

为什么要有这一套
----------------
`eval_nl2s_accuracy` 的 22 题在口径写清后连续 4 次 100%，对当前模型已无区分度。
但那不能推出"口径说清就没问题了"——那 22 题大多单表、单聚合。
真正会出错的是下面这类：三级分类归属、漏斗去重、分组内 Top N、窗口取最新、
跨表比例。本题集把这些单独拎出来测，**题面同样不写任何字段名和枚举值**。

与 eval_nl2s_accuracy 的关系
----------------------------
- 同一套比对器（_compare）、同一套 gold/alt 无歧义自检。
- 分开跑，因为两者的"通过含义"不同：
    eval_nl2s_accuracy  -> 基础口径落地能力（已饱和）
    eval_nl2s_hard      -> 复杂查询能力（本题集，仍有区分度）
- 门槛默认 0.75：难题集噪声更大，且演示库只有 20~24 行，个别题本身脆。

跑法：
    python -m plugins.nl2s.tests.eval_nl2s_hard
    python -m plugins.nl2s.tests.eval_nl2s_hard --only 分类 --json out.json
    python -m plugins.nl2s.tests.eval_nl2s_hard --min-acc 0.9

退出码：正确率 < min-acc 返回 1。
"""
import argparse
import json
import os
import time

from .. import db as dbmod
from .. import plugin
from .eval_nl2s_accuracy import DB, _compare

_AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
CATALOG = (os.environ.get("CATALOG_DIR")
           or os.path.join(_AGENT_ROOT, "data", "catalog"))

# (问题, gold SQL, alt SQL, 比对模式, 覆盖能力)
# alt 与 gold 必须结果完全一致——由 selftest_gold_unambiguous 一并断言。
CASES = [
    # 三级分类归属：明细 -> 商品 -> 二级类目 -> 一级类目。
    # 一级类目的 parent_id 为空，所以要用 COALESCE 回退到自己。
    # 【2026-11-24 修正】原 gold 用 COALESCE 只回溯一层，而商品存在挂在
    # 第 3 级类目（「智能手机」「手机配件」父级是 2 级「手机通讯」）的情况，
    # 会把 3 级商品的销量错记到 2 级类目名下。模型用递归 CTE 回溯到根才是对的。
    # 这题因此从"模型错"改判为"gold 错"——这正是加难题集的意义：
    # 单表简单题照不出 gold 自己的错。
    ("各一级分类的销量合计是多少（商品所属一级分类，销量按订单明细件数合计，含全部订单）",
     "WITH RECURSIVE up AS ("
     "  SELECT category_id AS cid, category_id AS root_id, parent_id"
     "  FROM 01_dim_category"
     "  UNION ALL"
     "  SELECT u.cid, c.category_id AS root_id, c.parent_id"
     "  FROM up u JOIN 01_dim_category c ON c.category_id = u.parent_id)"
     " SELECT r.category_name, SUM(oi.quantity) AS qty"
     " FROM up u"
     " JOIN 01_dim_category r ON r.category_id = u.root_id"
     " JOIN 03_dim_product p ON p.category_id = u.cid"
     " JOIN 05_fact_order_item oi ON oi.product_id = p.product_id"
     " WHERE u.parent_id IS NULL"
     " GROUP BY r.category_name",
     "SELECT root.category_name, SUM(oi.quantity) AS qty"
     " FROM 05_fact_order_item oi"
     " JOIN 03_dim_product p ON p.product_id = oi.product_id"
     " JOIN 01_dim_category c1 ON c1.category_id = p.category_id"
     " LEFT JOIN 01_dim_category c2 ON c2.category_id = c1.parent_id"
     " LEFT JOIN 01_dim_category c3 ON c3.category_id = c2.parent_id"
     " JOIN 01_dim_category root ON root.category_id ="
     "   CASE WHEN c3.category_id IS NOT NULL THEN c3.category_id"
     "        WHEN c2.category_id IS NOT NULL THEN c2.category_id"
     "        ELSE c1.category_id END"
     " GROUP BY root.category_name",
     "set", "三级分类溯源"),

    ("每个月的订单数是多少（按订单时间的月份分组，含全部订单状态）",
     "SELECT DATE_FORMAT(order_time, '%Y-%m') AS ym, COUNT(*) AS cnt"
     " FROM 04_fact_order GROUP BY DATE_FORMAT(order_time, '%Y-%m')",
     "SELECT LEFT(DATE_FORMAT(order_time, '%Y-%m-%d'), 7) AS ym, COUNT(*) AS cnt"
     " FROM 04_fact_order GROUP BY LEFT(DATE_FORMAT(order_time, '%Y-%m-%d'), 7)",
     "set", "时间分组"),

    ("下单后已支付的订单有多少个（订单表里存在支付成功记录的订单，按订单去重）",
     "SELECT COUNT(DISTINCT o.order_id) AS v FROM 04_fact_order o"
     " JOIN 06_fact_payment p ON p.order_id = o.order_id"
     " WHERE p.pay_status = 'success'",
     "SELECT COUNT(*) AS v FROM 04_fact_order o WHERE EXISTS"
     " (SELECT 1 FROM 06_fact_payment p WHERE p.order_id = o.order_id"
     "  AND p.pay_status = 'success')",
     "set", "漏斗去重"),

    ("买了 2 件及以上商品的订单有多少个（按订单把明细件数合计，合计大于 1 的订单）",
     "SELECT COUNT(*) AS v FROM (SELECT order_id FROM 05_fact_order_item"
     " GROUP BY order_id HAVING SUM(quantity) > 1) t",
     "SELECT COUNT(*) AS v FROM (SELECT order_id, SUM(quantity) AS q"
     " FROM 05_fact_order_item GROUP BY order_id) t WHERE t.q > 1",
     "set", "HAVING 筛选"),

    ("同一订单存在多条支付记录的订单有多少个（支付记录数大于 1，不区分支付状态）",
     "SELECT COUNT(*) AS v FROM (SELECT order_id FROM 06_fact_payment"
     " GROUP BY order_id HAVING COUNT(*) > 1) t",
     "SELECT COUNT(*) AS v FROM (SELECT order_id, COUNT(*) AS c"
     " FROM 06_fact_payment GROUP BY order_id) t WHERE t.c > 1",
     "set", "分组计数筛选"),

    ("退款订单占全部订单的比例是多少（百分比，保留两位小数，含已取消订单）",
     "SELECT ROUND(COUNT(DISTINCT r.order_id) * 100.0"
     "   / (SELECT COUNT(*) FROM 04_fact_order), 2) AS v FROM 08_fact_refund r",
     "SELECT ROUND((SELECT COUNT(DISTINCT order_id) FROM 08_fact_refund) * 100.0"
     "   / (SELECT COUNT(*) FROM 04_fact_order), 2) AS v",
     "set", "跨表比例"),

    ("各支付渠道的支付成功金额合计和成功笔数分别是多少（只统计支付成功）",
     "SELECT pay_channel, ROUND(SUM(pay_amount), 2) AS amt, COUNT(*) AS cnt"
     " FROM 06_fact_payment WHERE pay_status = 'success' GROUP BY pay_channel",
     "SELECT pay_channel, ROUND(SUM(pay_amount), 2) AS amt, COUNT(1) AS cnt"
     " FROM 06_fact_payment WHERE pay_status LIKE 'success' GROUP BY pay_channel",
     "set", "多指标分组"),

    ("每个订单最近一次状态变更后的状态是什么（取该订单变更时间最晚的一条记录）",
     "SELECT l.order_id, l.to_status FROM 10_fact_order_status_log l"
     " JOIN (SELECT order_id, MAX(change_time) AS mt"
     "       FROM 10_fact_order_status_log GROUP BY order_id) m"
     "   ON m.order_id = l.order_id AND m.mt = l.change_time",
     "SELECT l.order_id, l.to_status FROM 10_fact_order_status_log l"
     " WHERE l.change_time = (SELECT MAX(x.change_time)"
     "   FROM 10_fact_order_status_log x WHERE x.order_id = l.order_id)",
     "set", "窗口取最新"),

    # 【2026-11-24 修正】原题面只写"两个时间都有的记录"，但数据里有 2 条
    # receive_time 早于 ship_time 的脏记录（3007、3017，时长分别为 -409h、-144h），
    # 算进去会把均值从 51.1h 拉到 7.4h。题面必须把"只算正常签收"说清，
    # 否则 gold 本身就是个坑。
    ("已正常签收的发货平均签收时长是多少小时（状态为已签收，且签收时间晚于发货时间，"
     "保留一位小数）",
     "SELECT ROUND(AVG(TIMESTAMPDIFF(HOUR, ship_time, receive_time)), 1) AS v"
     " FROM 07_fact_shipment"
     " WHERE ship_status = 'delivered'"
     "   AND receive_time IS NOT NULL AND ship_time IS NOT NULL"
     "   AND receive_time > ship_time",
     "SELECT ROUND(SUM(TIMESTAMPDIFF(HOUR, ship_time, receive_time))"
     "   / COUNT(*), 1) AS v FROM 07_fact_shipment"
     " WHERE ship_status LIKE 'delivered'"
     "   AND receive_time IS NOT NULL AND ship_time IS NOT NULL"
     "   AND TIMESTAMPDIFF(HOUR, ship_time, receive_time) > 0",
     "set", "时间差聚合"),

    ("没有任何评价的商品有多少个（商品表里有、评价表里从未出现过的商品数）",
     "SELECT COUNT(*) AS v FROM 03_dim_product p"
     " WHERE NOT EXISTS (SELECT 1 FROM 09_fact_review r"
     "                   WHERE r.product_id = p.product_id)",
     "SELECT COUNT(*) AS v FROM 03_dim_product p"
     " WHERE p.product_id NOT IN (SELECT product_id FROM 09_fact_review)",
     "set", "反连接"),

    ("每个仓库发货量最多的快递公司是哪家（按发货单量；单量相同时取快递公司名升序第一个；"
     "返回仓库、快递公司、该快递公司的单量三列）",
     "SELECT warehouse, express_company, c FROM ("
     "  SELECT warehouse, express_company, COUNT(*) AS c,"
     "    ROW_NUMBER() OVER (PARTITION BY warehouse"
     "      ORDER BY COUNT(*) DESC, express_company ASC) AS rn"
     "  FROM 07_fact_shipment GROUP BY warehouse, express_company) t"
     " WHERE rn = 1",
     "SELECT s.warehouse, s.express_company, s.c FROM ("
     "  SELECT warehouse, express_company, COUNT(*) AS c FROM 07_fact_shipment"
     "  GROUP BY warehouse, express_company) s"
     " JOIN (SELECT warehouse, MAX(c) AS mc FROM ("
     "        SELECT warehouse, express_company, COUNT(*) AS c"
     "        FROM 07_fact_shipment GROUP BY warehouse, express_company) x"
     "       GROUP BY warehouse) m"
     "   ON m.warehouse = s.warehouse AND m.mc = s.c"
     " WHERE s.express_company = (SELECT MIN(s2.express_company)"
     "   FROM (SELECT warehouse, express_company, COUNT(*) AS c"
     "         FROM 07_fact_shipment GROUP BY warehouse, express_company) s2"
     "   WHERE s2.warehouse = s.warehouse AND s2.c = s.c)",
     "set", "分组内 Top N"),

    ("订单明细里退款件数大于 0 的明细行有多少条（退款件数大于 0，不按订单去重）",
     "SELECT COUNT(*) AS v FROM 05_fact_order_item WHERE refund_qty > 0",
     "SELECT COUNT(1) AS v FROM 05_fact_order_item WHERE refund_qty >= 1",
     "set", "条件计数"),
]


def _run(sql):
    rows, cols, err = dbmod.execute(sql, DB, max_rows=200)
    if err:
        raise RuntimeError(str(err)[:200])
    return rows, cols


def run_one(text, gold, alt, mode, kind):
    rec = {"question": text, "kind": kind, "mode": mode, "gold_sql": gold}
    try:
        g_rows, g_cols = _run(gold)
    except Exception as e:  # noqa: BLE001
        rec.update(exec_ok=False, shape_ok=False, value_ok=False,
                   note="GOLD_ERROR: " + str(e)[:120], sql="", elapsed_ms=0)
        return rec
    if not g_rows:
        rec.update(exec_ok=False, shape_ok=False, value_ok=False,
                   note="GOLD_EMPTY", sql="", elapsed_ms=0)
        return rec

    ctx = {"data_dir": os.path.join(_AGENT_ROOT, "data"),
           "catalog_dir": CATALOG, "timeout_s": 120, "dry_run": False}
    t0 = time.time()
    try:
        env = plugin.run({"db": DB, "question": text, "max_rows": 100}, ctx)
    except Exception as e:  # noqa: BLE001
        env = {"ok": False, "error": {"code": "EXCEPTION", "message": str(e)[:120]}}
    elapsed = int((time.time() - t0) * 1000)

    data = (env.get("data") or {}) if env.get("ok") else {}
    rec["elapsed_ms"] = elapsed
    rec["sql"] = data.get("sql") or ""
    rec["exec_ok"] = bool(env.get("ok"))
    if not rec["exec_ok"]:
        rec["shape_ok"] = rec["value_ok"] = False
        rec["note"] = (env.get("error") or {}).get("code") or "FAILED"
        return rec

    shape_ok, value_ok, note = _compare(g_rows, g_cols,
                                        data.get("rows") or [],
                                        data.get("columns") or [], mode)
    rec["shape_ok"] = shape_ok
    rec["value_ok"] = value_ok
    rec["note"] = note
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--json", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "eval_hard_result.json"))
    ap.add_argument("--min-acc", type=float, default=0.75)
    args = ap.parse_args(argv)

    cases = [c for c in CASES if args.only in c[0]] if args.only else CASES
    if not cases:
        print("没有匹配的题目：%s" % args.only)
        return 2

    rows = []
    for text, gold, alt, mode, kind in cases:
        r = run_one(text, gold, alt, mode, kind)
        rows.append(r)
        flag = "OK " if r.get("value_ok") else ("~~ " if r.get("shape_ok") else "XX ")
        print("%s %-40s %-14s %5sms %s"
              % (flag, text[:38], kind[:14], r.get("elapsed_ms", 0),
                 (r.get("sql") or "")[:56]))
        if r.get("note"):
            print("     %s" % r["note"])

    valid = [r for r in rows if not str(r.get("note") or "").startswith(
        ("GOLD_ERROR", "GOLD_EMPTY"))]
    n = len(valid)
    if not n:
        print("没有有效题目")
        return 2

    exec_ok = sum(1 for r in valid if r.get("exec_ok"))
    shape_ok = sum(1 for r in valid if r.get("shape_ok"))
    value_ok = sum(1 for r in valid if r.get("value_ok"))
    acc = value_ok * 100.0 / n

    print()
    print("=" * 88)
    print("执行成功: %d/%d" % (exec_ok, n))
    print("形状一致: %d/%d = %.1f%%" % (shape_ok, n, shape_ok * 100.0 / n))
    print("结果正确率: %.1f%%（%d/%d）   <- execution accuracy" % (acc, value_ok, n))
    bad = [r for r in valid if not r.get("value_ok")]
    if bad:
        print("错题明细：")
        for r in bad:
            print("  - %-38s %s" % (r["question"][:36], r.get("note") or ""))
            if r.get("sql"):
                print("      生成: %s" % r["sql"][:110])
    lat = sorted(r["elapsed_ms"] for r in valid if r.get("elapsed_ms"))
    if lat:
        print("单题耗时: P50 %dms  P95 %dms"
              % (lat[len(lat) // 2], lat[min(len(lat) - 1, int(len(lat) * 0.95))]))

    with open(args.json, "w", encoding="utf-8") as f:
        json.dump({"db": DB, "n": n, "exec_ok": exec_ok, "shape_ok": shape_ok,
                   "value_ok": value_ok, "accuracy_pct": round(acc, 2),
                   "min_acc": args.min_acc, "rows": rows},
                  f, ensure_ascii=False, indent=2)
    print("结果已写入 %s" % args.json)

    if acc < args.min_acc * 100.0:
        print("未通过：%.1f%% < 门槛 %.1f%%" % (acc, args.min_acc * 100.0))
        return 1
    print("通过：%.1f%%（门槛 %.1f%%）" % (acc, args.min_acc * 100.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
