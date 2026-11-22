# -*- coding: utf-8 -*-
"""指标语义层自测：口径正确性 + 匹配边界。

盯三件事：
  1. 单指标算出来的数，必须等于独立 SQL 算出来的黄金值；
  2. 维度/过滤/时间能正确落到 SQL 上；
  3. **不该走指标路径的必须 skip**（歧义、维度越界），不能猜一个总数糊弄。

跑法（不调 LLM，秒级）：
    python -m plugins.nl2s.tests.selftest_metrics

黄金值怎么来的
--------------
全部用独立 SQL 直接算的，不是拿本模块的输出回填：
    销售额   = SUM(paid_amount) WHERE is_deleted=0 AND status IN ('completed','shipped','refunded')
    订单数   = COUNT(DISTINCT order_id) 同过滤
    GMV      = SUM(oi.line_amount) 同过滤
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from plugins.nl2s import db as dbmod  # noqa: E402
from plugins.nl2s import guard, metrics  # noqa: E402

DB = "excel_import"
CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def run(question, max_rows=100):
    """走一遍「匹配 -> 拼 SQL -> 安全校验 -> 执行」。"""
    mres = metrics.try_answer(question, DB, max_rows=max_rows)
    if not mres or not mres.get("sql"):
        return mres, None
    sql, err = guard.guard_sql(mres["sql"], max_rows)
    if err:
        return mres, {"guard_error": err}
    rows, cols, ex = dbmod.execute(sql, DB, max_rows)
    return mres, {"rows": rows, "cols": cols, "error": ex, "sql": sql}


def value_of(res):
    rows = (res or {}).get("rows") or []
    return rows[0].get("value") if rows else None


def close(a, b, tol=0.011):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def main():
    # ---------- 1. 单指标：数值必须对 ----------
    singles = [
        ("销售额是多少", "paid_sales", 31269.7),
        ("上个月销售额", "paid_sales", None),           # 只验时间标签，见下
        ("6月销售额", "paid_sales", 0.0),
        ("GMV 是多少", "gmv", 32439.7),
        ("一共有多少订单", "order_count", 16),
        ("有多少客户", "customer_count", 16),
        ("客单价是多少", "aov", 1954.36),
        ("人均消费是多少", "arpu", 1954.36),
        ("退款金额是多少", "refund_amount", 1107.9),
        ("卖了多少件", "item_qty", 21),
    ]
    for q, key, expect in singles:
        mres, res = run(q)
        got_key = (mres or {}).get("metric")
        check("指标识别：%s -> %s" % (q, key), got_key == key,
              "实际=%s skip=%s" % (got_key, (mres or {}).get("skip")))
        if expect is not None:
            v = value_of(res)
            check("数值正确：%s = %s" % (q, expect), close(v, expect),
                  "实际=%s sql=%s" % (v, (res or {}).get("sql", "")[:90]))

    # ---------- 2. 时间：基于数据截止日，不是 CURDATE ----------
    mres, res = run("上个月销售额")
    sql = (res or {}).get("sql") or (mres or {}).get("sql") or ""
    check("时间标签：上个月", (mres or {}).get("time") == "上月",
          "实际=%s" % (mres or {}).get("time"))
    check("时间区间：落在 2026-05（数据截止 2026-06）", "2026-05-01" in sql,
          sql[:120])

    mres, _ = run("6月销售额")
    check("时间标签：6月", (mres or {}).get("time") == "6月",
          "实际=%s" % (mres or {}).get("time"))

    # ---------- 3. 维度序列 ----------
    series = [
        ("每个城市的销售额", "paid_sales", ["city"], "郑州", 7498.0),
        # 订单级 paid_amount 不能按品牌拆（JOIN 明细会按行重复计数），
        # 自动切到 gmv（line_amount）；Apple 9097 是独立 SQL 算出来的黄金值，
        # 旧断言 14796 其实是 fanout 的错误值（2026-11-22 修正）。
        ("各品牌的销售额", "gmv", ["brand"], "Apple", 9097.0),
        ("各渠道的订单数", "order_count", ["channel"], "app", 7),
    ]
    for q, key, dims, top_name, top_val in series:
        mres, res = run(q)
        check("序列指标：%s" % q, (mres or {}).get("metric") == key,
              "实际=%s" % (mres or {}).get("metric"))
        check("序列维度：%s -> %s" % (q, dims), (mres or {}).get("dims") == dims,
              "实际=%s" % (mres or {}).get("dims"))
        rows = (res or {}).get("rows") or []
        first = rows[0] if rows else {}
        name = first.get(dims[0]) if dims else None
        check("序列首行：%s 第一名 %s=%s" % (q, top_name, top_val),
              name == top_name and close(first.get("value"), top_val),
              "实际=%s" % (first,))

    # ---------- 4. 维度过滤 ----------
    filters = [
        ("深圳的销售额", "paid_sales", {"dim": "city", "value": "深圳"}, 5699.0),
        # 按品牌过滤同样要 JOIN 明细，paid_amount 会重复计数 → 切 gmv
        ("Apple 的销售额", "gmv", {"dim": "brand", "value": "Apple"}, 9097.0),
    ]
    for q, key, expect_f, expect_v in filters:
        mres, res = run(q)
        check("过滤识别：%s" % q, (mres or {}).get("filters") == [expect_f],
              "实际=%s" % (mres or {}).get("filters"))
        check("过滤后数值：%s = %s" % (q, expect_v), close(value_of(res), expect_v),
              "实际=%s" % value_of(res))

    # ---------- 5. 必须 skip 的情况 ----------
    skips = [
        ("你好", "闲聊"),
        ("各品牌的退款金额", "退款指标不支持按品牌拆"),
        ("深圳的退款金额", "退款指标不支持按城市过滤"),
        ("订单量和客户数", "两个指标同长度，歧义"),
        ("上季度销售额", "季度时间不支持，不能当成全时段"),
        ("平均销售额是多少", "平均不能用 SUM 冒充"),
        ("销售额最高的城市", "最高/排名不能用 SUM 冒充"),
        # 未配置的维度绝不能退化成「全局汇总」——那是执行成功但答非所问
        ("各个快递公司发货了多少单", "快递公司不是维度"),
        ("每个门店的销售额", "门店不是维度"),
    ]
    for q, why in skips:
        mres = metrics.try_answer(q, DB)
        skipped = bool(mres and mres.get("skip") and not mres.get("sql"))
        check("正确回退：%s（%s）" % (q, why), skipped,
              "实际=%s" % (mres,))

    # 反过来：含「分」但不是分组的词（分析）不能误伤
    for q in ("分析各城市的销售额", "按照城市看销售额"):
        mres = metrics.try_answer(q, DB)
        check("不误伤：%s 仍走指标路径" % q, bool((mres or {}).get("sql")),
              "实际=%s" % (mres or {}).get("skip"))

    # 「平均客单价」里的「平均」只是修饰语：客单价本身就是比值，应走 aov，
    # 而且分母必须是订单数（曾因回退 LLM 被算成 ARPU，分母用了客户数）
    mres = metrics.try_answer("平均客单价是多少", DB)
    sql = (mres or {}).get("sql") or ""
    check("冗余修饰：平均客单价走 aov（分母=订单数）",
          "COUNT(DISTINCT o.order_id)" in sql, sql[-70:])
    # 但普通求和指标问「平均」仍必须拒绝
    mres = metrics.try_answer("平均销售额是多少", DB)
    check("仍然拒绝：平均销售额（SUM 不能冒充平均）",
          bool(mres and mres.get("skip")), "实际=%s" % (mres or {}))

    # 「前 5 个」要真的落到 LIMIT 5，不能返回全部再让用户自己看
    mres = metrics.try_answer("前5个品牌的销售额", DB)
    sql = (mres or {}).get("sql") or ""
    check("限量：前5个品牌的销售额 -> LIMIT 5", "LIMIT 5" in sql, sql[-60:])

    # ---------- 6. 跨库候选：按命中长度排序，等长按库名稳定 ----------
    r1 = metrics.rank_hits([("excel_import", {}, 2), ("demo_aftersale", {}, 3)])
    check("候选排序：更具体的在前", r1[0][0] == "demo_aftersale", r1[0][0])
    r2 = metrics.rank_hits([("b", {}, 3), ("a", {}, 3)])
    check("候选排序：等长按库名", [x[0] for x in r2] == ["a", "b"], [x[0] for x in r2])
    check("候选排序：空输入", metrics.rank_hits([]) == [])

    # ---------- 7. 生成的 SQL 必须过 guard ----------
    for q in ("销售额是多少", "每个城市的销售额", "深圳的销售额"):
        mres = metrics.try_answer(q, DB)
        sql, err = guard.guard_sql(mres["sql"], 100)
        check("SQL 过安全校验：%s" % q, err is None and "LIMIT" in sql.upper(), err or "")

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-46s %s" % ("OK" if ok else "FAIL", name, detail))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
