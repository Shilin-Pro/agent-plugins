# -*- coding: utf-8 -*-
"""200 题评测：指标路径的覆盖率、准确率、正确拒绝率、延迟分位。

结构
----
20 个场景 × 5 种问法 = 100 条"应该走指标路径"的题
20 个反例 × 5 种问法 = 100 条"必须拒绝回退"的题
合计 200。

黄金值从哪来
------------
每个场景带一条**独立写的 SQL**（不复用 metrics.render），运行时先执行它拿到
期望值，再跑被测链路比对。这样两边同时写错同一个 bug 的概率很低。

口径
----
coverage  = 命中的题 / 100            （匹配能力）
accuracy  = 数值正确的题 / 命中题        （命中之后算得对不对）
rejection = 正确拒绝的题 / 100          （知道什么不该答）
p50/p95   = 指标路径耗时（不含进程启动）

跑法：
    python -m plugins.nl2s.tests.eval_metrics_200
    python -m plugins.nl2s.tests.eval_metrics_200 --json out.json
"""
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from plugins.nl2s import db as dbmod  # noqa: E402
from plugins.nl2s import guard, metrics  # noqa: E402

DB = "excel_import"
# 「已支付」口径的唯一来源是 data/semantics/excel_import.json 的 status_groups.paid。
# 2026-11-21 加入 'paid'（已支付未发货）：订单 3006 的真实状态就是它，
# CSV 与状态日志为证；漏掉会把一笔 5099 元的订单排除在销售额外。
# 改口径时这里必须跟着改——两边写错同一个 bug 概率低，但两边口径不一致概率高。
PAID = "o.is_deleted=0 AND o.order_status IN ('completed','paid','shipped','refunded')"

# (key, 维度, 过滤, 五种问法, 独立黄金 SQL, 比较方式)
# check: "value" 比标量；"top" 比第一名（维度和值都比）
SCENARIOS = [
    ("paid_sales", [], [], [
        "销售额是多少", "现在销售额多少", "帮我查下销售额", "成交额是多少", "营业额有多少"],
     "SELECT ROUND(SUM(paid_amount),2) v FROM 04_fact_order o WHERE " + PAID, "value"),

    ("gmv", [], [], [
        "GMV 是多少", "gmv多少", "商品金额是多少", "原价金额有多少", "查一下GMV"],
     "SELECT ROUND(SUM(oi.line_amount),2) v FROM 04_fact_order o "
     "JOIN 05_fact_order_item oi ON o.order_id=oi.order_id WHERE " + PAID, "value"),

    ("order_count", [], [], [
        "订单数是多少", "一共有多少订单", "订单量多少", "多少单", "订单总数是多少"],
     "SELECT COUNT(DISTINCT o.order_id) v FROM 04_fact_order o WHERE " + PAID, "value"),

    ("customer_count", [], [], [
        "客户数是多少", "有多少客户", "客户人数多少", "买家数是多少", "客户总数是多少"],
     "SELECT COUNT(DISTINCT o.customer_id) v FROM 04_fact_order o WHERE " + PAID, "value"),

    ("aov", [], [], [
        "客单价是多少", "客单价多少", "平均订单金额是多少", "单均金额多少", "查一下客单价"],
     "SELECT ROUND(SUM(o.paid_amount)/COUNT(DISTINCT o.order_id),2) v "
     "FROM 04_fact_order o WHERE " + PAID, "value"),

    ("arpu", [], [], [
        "人均消费是多少", "人均金额多少", "平均消费是多少", "人均客单多少", "查一下人均消费"],
     "SELECT ROUND(SUM(o.paid_amount)/COUNT(DISTINCT o.customer_id),2) v "
     "FROM 04_fact_order o WHERE " + PAID, "value"),

    ("refund_amount", [], [], [
        "退款金额是多少", "退款额多少", "退款总额是多少", "退了多少钱", "查一下退款金额"],
     "SELECT ROUND(SUM(refund_amount),2) v FROM 08_fact_refund "
     "WHERE refund_status='completed'", "value"),

    ("item_qty", [], [], [
        "销量是多少", "卖了多少件", "件数是多少", "商品件数多少", "卖出多少件"],
     "SELECT SUM(oi.quantity) v FROM 04_fact_order o "
     "JOIN 05_fact_order_item oi ON o.order_id=oi.order_id WHERE " + PAID, "value"),

    ("paid_sales", ["city"], [], [
        "每个城市的销售额", "各城市销售额是多少", "按城市统计销售额", "分城市看销售额",
        "各个城市成交额多少"],
     "SELECT o.receiver_city k, ROUND(SUM(o.paid_amount),2) v FROM 04_fact_order o "
     "WHERE " + PAID + " GROUP BY o.receiver_city ORDER BY v DESC", "top"),

    # 品牌是商品行粒度：订单级 paid_amount 直接 JOIN 明细会按行重复计数
    # （Apple 14796 vs 正确 9097）。语义层配了 split_metric=gmv，
    # 这里黄金值也必须用行金额，才能测得同一口径。
    ("gmv", ["brand"], [], [
        "各品牌的销售额", "每个品牌销售额多少", "按品牌统计销售额", "分品牌看成交额",
        "各个品牌卖了多少"],
     "SELECT p.brand k, ROUND(SUM(oi.line_amount),2) v FROM 04_fact_order o "
     "JOIN 05_fact_order_item oi ON o.order_id=oi.order_id "
     "JOIN 03_dim_product p ON oi.product_id=p.product_id "
     "WHERE " + PAID + " GROUP BY p.brand ORDER BY v DESC", "top"),

    ("paid_sales", ["channel"], [], [
        "各渠道的销售额", "每个渠道销售额多少", "按渠道统计销售额", "分渠道看成交额",
        "各个渠道卖了多少"],
     "SELECT o.channel k, ROUND(SUM(o.paid_amount),2) v FROM 04_fact_order o "
     "WHERE " + PAID + " GROUP BY o.channel ORDER BY v DESC", "top"),

    ("order_count", ["city"], [], [
        "每个城市的订单数", "各城市订单量", "按城市统计订单数", "分城市看订单数",
        "各个城市多少单"],
     "SELECT o.receiver_city k, COUNT(DISTINCT o.order_id) v FROM 04_fact_order o "
     "WHERE " + PAID + " GROUP BY o.receiver_city ORDER BY v DESC", "top"),

    ("customer_count", ["channel"], [], [
        "各渠道的客户数", "每个渠道有多少客户", "按渠道统计客户数", "分渠道看客户人数",
        "各个渠道买家数"],
     "SELECT o.channel k, COUNT(DISTINCT o.customer_id) v FROM 04_fact_order o "
     "WHERE " + PAID + " GROUP BY o.channel ORDER BY v DESC", "top"),

    ("item_qty", ["category"], [], [
        "各分类的销量", "每个品类卖了多少件", "按分类统计销量", "分品类看销量",
        "各个类目商品件数"],
     "SELECT cat.category_name k, SUM(oi.quantity) v FROM 04_fact_order o "
     "JOIN 05_fact_order_item oi ON o.order_id=oi.order_id "
     "JOIN 03_dim_product p ON oi.product_id=p.product_id "
     "JOIN 01_dim_category cat ON p.category_id=cat.category_id "
     "WHERE " + PAID + " GROUP BY cat.category_name ORDER BY v DESC", "top"),

    ("aov", ["city"], [], [
        "每个城市的客单价", "各城市客单价多少", "按城市统计客单价", "分城市看客单价",
        "各个城市平均订单金额"],
     "SELECT o.receiver_city k, ROUND(SUM(o.paid_amount)/COUNT(DISTINCT o.order_id),2) v "
     "FROM 04_fact_order o WHERE " + PAID +
     " GROUP BY o.receiver_city ORDER BY v DESC", "top"),

    ("paid_sales", [], [{"dim": "city", "value": "深圳"}], [
        "深圳的销售额", "深圳销售额是多少", "查一下深圳的成交额", "深圳卖了多少",
        "深圳这个城市营业额多少"],
     "SELECT ROUND(SUM(paid_amount),2) v FROM 04_fact_order o "
     "WHERE " + PAID + " AND o.receiver_city='深圳'", "value"),

    ("gmv", [], [{"dim": "brand", "value": "Apple"}], [
        "Apple 的销售额", "Apple 的销售额是多少",
        "查一下 Apple 的成交额", "Apple 卖了多少", "Apple 品牌营业额多少"],
     "SELECT ROUND(SUM(oi.line_amount),2) v FROM 04_fact_order o "
     "JOIN 05_fact_order_item oi ON o.order_id=oi.order_id "
     "JOIN 03_dim_product p ON oi.product_id=p.product_id "
     "WHERE " + PAID + " AND p.brand='Apple'", "value"),

    ("order_count", [], [{"dim": "channel", "value": "app"}], [
        "app 渠道的订单数", "app 有多少订单", "查一下 app 渠道订单量",
        "app 渠道多少单", "app 的订单数是多少"],
     "SELECT COUNT(DISTINCT order_id) v FROM 04_fact_order o "
     "WHERE " + PAID + " AND o.channel='app'", "value"),

    ("paid_sales", [], [], [
        "2026年3月的销售额", "3月销售额是多少", "查一下2026年3月成交额",
        "2026年3月营业额多少", "3月份卖了多少钱"],
     "SELECT ROUND(SUM(paid_amount),2) v FROM 04_fact_order o WHERE " + PAID +
     " AND o.order_time>='2026-03-01' AND o.order_time<'2026-04-01'", "value"),

    ("paid_sales", [], [], [
        "6月销售额", "6月份销售额是多少", "查一下6月成交额",
        "6月营业额多少", "6月卖了多少钱"],
     "SELECT ROUND(COALESCE(SUM(paid_amount),0),2) v FROM 04_fact_order o WHERE " + PAID +
     " AND o.order_time>='2026-06-01' AND o.order_time<'2026-07-01'", "value"),
]

# 必须拒绝的题：语义层听不懂，就该交回 LLM，而不是猜一个数
NEGATIVES = [
    "上季度销售额", "平均销售额是多少", "销售额最高的城市", "销售额占比是多少",
    "各品牌的退款金额", "深圳的退款金额", "订单量和客户数", "销售额同比增长多少",
    "今天销售额多少", "昨天卖了多少", "本周销售额", "上周成交额",
    "近三个月销售额", "销售额环比", "各品类的退款金额", "退款金额最高的城市",
    "订单数中位数", "销售额累计到多少", "今年第一季度销售额", "销售额和退款额差多少",
]

PARAPHRASE = ["{}", "查一下{}", "帮我看看{}", "{}是多少", "{}怎么样"]


def _run_gold(sql):
    rows, cols, err = dbmod.execute(sql, DB, 200)
    if err:
        raise RuntimeError("黄金 SQL 执行失败: %s\n%s" % (err, sql))
    return rows


def _pct(a, b):
    return 0.0 if not b else 100.0 * a / b


def main(argv):
    json_out = None
    if "--json" in argv:
        json_out = argv[argv.index("--json") + 1]

    # 先算黄金值（每场景一次）
    gold = []
    for key, dims, filters, questions, gsql, mode in SCENARIOS:
        rows = _run_gold(gsql)
        gold.append(rows[0] if mode == "value" else rows[0])

    results = {"positive": [], "negative": [], "latency_ms": []}
    matched = correct = 0
    total_pos = 0

    for (key, dims, filters, questions, gsql, mode), g in zip(SCENARIOS, gold):
        for q in questions:
            total_pos += 1
            t0 = time.perf_counter()
            mres = metrics.try_answer(q, DB)
            hit = bool(mres and mres.get("sql"))
            elapsed = (time.perf_counter() - t0) * 1000
            results["latency_ms"].append(round(elapsed, 2))
            if not hit:
                results["positive"].append({"q": q, "ok": False, "why": "未命中",
                                            "detail": (mres or {}).get("skip")})
                continue
            matched += 1
            sql, err = guard.guard_sql(mres["sql"], 100)
            if err:
                results["positive"].append({"q": q, "ok": False, "why": "guard",
                                            "detail": err})
                continue
            rows, cols, ex = dbmod.execute(sql, DB, 100)
            if ex:
                results["positive"].append({"q": q, "ok": False, "why": "执行失败",
                                            "detail": str(ex)[:120]})
                continue
            ok = True
            detail = ""
            if mres.get("metric") != key or mres.get("dims") != dims:
                ok, detail = False, "指标/维度不符：%s %s" % (mres.get("metric"), mres.get("dims"))
            elif [[f["dim"], f["value"]] for f in (mres.get("filters") or [])] != \
                    [[f["dim"], f["value"]] for f in filters]:
                ok, detail = False, "过滤不符：%s" % (mres.get("filters"),)
            else:
                got = (rows or [{}])[0]
                if mode == "value":
                    gv = list(g.values())[0]
                    if not _close(got.get("value"), gv):
                        ok, detail = False, "值不符：%s != %s" % (got.get("value"), gv)
                else:
                    items = list(g.items())
                    gk, gv = items[0][1], items[1][1]
                    if got.get(dims[0]) != gk or not _close(got.get("value"), gv):
                        ok, detail = False, "首行不符：%s != %s/%s" % (got, gk, gv)
            correct += 1 if ok else 0
            results["positive"].append({"q": q, "ok": ok, "why": detail})

    rejected = 0
    for base in NEGATIVES:
        for q in (base if "{" in base else [p.format(base) for p in PARAPHRASE][:5]):
            mres = metrics.try_answer(q, DB)
            ok = bool(mres and mres.get("skip") and not mres.get("sql"))
            rejected += 1 if ok else 0
            results["negative"].append({"q": q, "ok": ok,
                                        "why": "" if ok else "误命中指标路径"})

    lat = sorted(results["latency_ms"])
    p50 = statistics.median(lat) if lat else 0
    p95 = lat[int(len(lat) * 0.95) - 1] if lat else 0
    total_neg = len(results["negative"])
    summary = {
        "total": total_pos + total_neg,
        "positive": total_pos,
        "negative": total_neg,
        "coverage_pct": round(_pct(matched, total_pos), 1),
        "accuracy_pct": round(_pct(correct, matched), 1),
        "rejection_pct": round(_pct(rejected, total_neg), 1),
        "p50_ms": round(p50, 1),
        "p95_ms": round(p95, 1),
        "matched": matched,
        "correct": correct,
        "rejected": rejected,
    }
    results["summary"] = summary

    print("=" * 62)
    print("200 题评测（指标路径，不调 LLM）")
    print("=" * 62)
    print("  正例题        %d（应走指标路径）" % total_pos)
    print("  反例题        %d（必须拒绝回退）" % total_neg)
    print("  覆盖率        %.1f%%  (%d/%d)" % (summary["coverage_pct"], matched, total_pos))
    print("  准确率        %.1f%%  (%d/%d，占命中)" % (
        summary["accuracy_pct"], correct, matched))
    print("  正确拒绝率    %.1f%%  (%d/%d)" % (
        summary["rejection_pct"], rejected, total_neg))
    print("  延迟 P50/P95  %.1f / %.1f ms" % (p50, p95))

    bad = [x for x in results["positive"] if not x["ok"]] + \
          [x for x in results["negative"] if not x["ok"]]
    if bad:
        print("\n失败明细（前 12 条）：")
        for x in bad[:12]:
            print("  - %-22s %s" % (x["q"], x["why"]))
    print("\n失败合计: %d" % len(bad))

    if json_out:
        os.makedirs(os.path.dirname(os.path.abspath(json_out)), exist_ok=True)
        with open(json_out, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=1)
        print("报告已写入 %s" % json_out)
    return 1 if bad else 0


def _close(a, b, tol=0.011):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
