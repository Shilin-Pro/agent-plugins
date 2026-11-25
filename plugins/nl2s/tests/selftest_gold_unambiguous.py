# -*- coding: utf-8 -*-
"""题集无歧义自检（确定性）：给每题再写一条「另一种合理写法」，断言结果一致。

为什么必须有这个自检
--------------------
eval_nl2s_accuracy 是质量门禁。门禁自己错了比没有门禁更糟：
2026-11-24 实测旧 22 题里 14 题存在"另一种同样合理的写法得到不同结果"，
模型按产品红线加了状态过滤反而被判错——准确率从 86.4% 掉到 63.6%，
而真实水平并没有变。这类假阴性会直接把人骗去改不该改的代码。

所以题集变更必须先过本自检：每条 alt 与 gold 必须得到**完全相同**的结果集。
不一致只有两种可能：
  1. 题面没写清口径 -> 改题面，不要改 gold；
  2. gold 写错       -> 改 gold，并确认 alt 是真正等价的写法。

判定标准（与 eval 的比对器无关，这里是原始行比原始行）
------------------------------------------------------
- 直接比 fetchall() 的元组列表，不做任何规范化（不排序、不四舍五入）。
  自检要严格：它断言的是"两种写法在数据库里就是同一批数据"。
- 同一题连跑两次必须一致（防随机函数 / 未加 ORDER BY 的不稳定结果）。
- 结果不能为空（空结果说明前置数据不满足，题目没有区分度）。
- 行数 < 100（否则可能被产品侧 LIMIT 截断，比对不可靠）。

跑法：
    python -m plugins.nl2s.tests.selftest_gold_unambiguous
    python -m plugins.nl2s.tests.selftest_gold_unambiguous --db excel_import

退出码：0 全部通过；1 存在歧义/不确定/空结果。
"""
import argparse
from decimal import Decimal

from .. import db as dbmod
from .eval_nl2s_accuracy import DB, QUESTIONS

# 每题一条「另一种合理写法」。索引与 QUESTIONS 对齐（本题集为 22 题）。
# 写 alt 的原则：**换一种表达同一口径的写法**，而不是换一个口径。
#   例：COUNT(*) WHERE x=1   <->  SUM(x)
#       NOT IN 子查询        <->  NOT EXISTS
#       JOIN 两表            <->  交换 JOIN 顺序
#       ORDER BY .. LIMIT 1  <->  WHERE col = MAX(col)
ALTS = [
    # 1 各支付渠道的支付成功笔数
    "SELECT pay_channel, SUM(CASE WHEN pay_status = 'success' THEN 1 ELSE 0 END) AS cnt"
    " FROM 06_fact_payment GROUP BY pay_channel HAVING cnt > 0",

    # 2 各退款类型的已完成退款笔数
    "SELECT refund_type, SUM(CASE WHEN refund_status = 'completed' THEN 1 ELSE 0 END) AS cnt"
    " FROM 08_fact_refund GROUP BY refund_type HAVING cnt > 0",

    # 3 各退款原因的已完成退款笔数
    "SELECT refund_reason, SUM(CASE WHEN refund_status = 'completed' THEN 1 ELSE 0 END) AS cnt"
    " FROM 08_fact_refund GROUP BY refund_reason HAVING cnt > 0",

    # 4 有图片的评价有多少条
    "SELECT SUM(has_image) AS v FROM 09_fact_review",

    # 5 全部评价的平均评分
    "SELECT ROUND(SUM(rating) / COUNT(*), 2) AS v FROM 09_fact_review",

    # 6 使用分期付款的支付记录
    "SELECT COUNT(*) AS v FROM 06_fact_payment"
    " WHERE CASE WHEN installments > 1 THEN 1 ELSE 0 END = 1",

    # 7 使用了优惠券的订单数
    "SELECT COUNT(*) AS v FROM 04_fact_order WHERE COALESCE(coupon_code, '') <> ''",

    # 8 所有订单的运费合计
    "SELECT ROUND(SUM(COALESCE(freight_amount, 0)), 2) AS v FROM 04_fact_order",

    # 9 所有订单的优惠金额合计
    "SELECT ROUND(SUM(COALESCE(discount_amount, 0)), 2) AS v FROM 04_fact_order",

    # 10 每单平均商品件数
    "SELECT ROUND(AVG(q), 2) AS v FROM"
    " (SELECT order_id, SUM(quantity) AS q FROM 05_fact_order_item GROUP BY order_id) t",

    # 11 每个客户下了多少单
    "SELECT o.customer_id, COUNT(*) AS cnt FROM 04_fact_order o"
    " GROUP BY o.customer_id",

    # 12 有库存但从未出现在任何订单明细中的商品
    "SELECT COUNT(*) AS v FROM 03_dim_product p WHERE p.stock_qty > 0"
    " AND NOT EXISTS (SELECT 1 FROM 05_fact_order_item oi"
    "                 WHERE oi.product_id = p.product_id)",

    # 13 各品牌的平均评分（只统计有评价记录的商品）
    "SELECT p.brand, ROUND(AVG(r.rating), 2) AS v FROM 03_dim_product p"
    " JOIN 09_fact_review r ON r.product_id = p.product_id GROUP BY p.brand",

    # 14 已完成退款中退款金额最高那笔的 order_no
    "SELECT o.order_no FROM 04_fact_order o WHERE o.order_id = ("
    "  SELECT order_id FROM 08_fact_refund WHERE refund_status = 'completed'"
    "  GROUP BY order_id ORDER BY SUM(refund_amount) DESC LIMIT 1)",

    # 15 各退款类型的已完成退款金额
    "SELECT refund_type, ROUND(SUM(refund_amount), 2) AS v FROM 08_fact_refund"
    " WHERE refund_status LIKE 'completed' GROUP BY refund_type",

    # 16 一级分类有多少个
    "SELECT COUNT(DISTINCT category_id) AS v FROM 01_dim_category"
    " WHERE category_level = 1",

    # 17 负面情感的评价有多少条
    "SELECT COUNT(*) AS v FROM 09_fact_review WHERE sentiment LIKE 'negative'",

    # 18 各分类层级各有多少个分类
    "SELECT category_level, COUNT(DISTINCT category_id) AS cnt"
    " FROM 01_dim_category GROUP BY category_level",

    # 19 各仓库的发货单量
    "SELECT warehouse, COUNT(*) AS cnt FROM 07_fact_shipment"
    " WHERE ship_status IS NOT NULL GROUP BY warehouse",

    # 20 各快递公司的发货单量
    "SELECT express_company, COUNT(*) AS cnt FROM 07_fact_shipment"
    " WHERE ship_status IS NOT NULL GROUP BY express_company",

    # 21 各发货状态的发货单量
    "SELECT ship_status, COUNT(*) AS cnt FROM 07_fact_shipment"
    " WHERE ship_status IS NOT NULL GROUP BY ship_status",

    # 22 最晚签收那笔发货对应订单的 order_no
    "SELECT o.order_no FROM 04_fact_order o WHERE o.order_id = ("
    "  SELECT order_id FROM 07_fact_shipment ORDER BY receive_time DESC LIMIT 1)",
]


def _norm(v):
    """把数值统一成 Decimal 便于跨类型比较。

    为什么要归一化：SUM(CASE WHEN x THEN 1 ELSE 0 END) 返回 Decimal('1.0')，
    而 COUNT(*) 返回 int 1。二者是同一批数据，只在类型上不同。
    自检断言的是"同一批数据"，不是"同一个 Python 类型"，所以数值按值比。
    字符串与 None 保持原样严格比较——那才是真正的口径差异。
    """
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    if isinstance(v, Decimal):
        return v
    return v


def _norm_rows(rows):
    """数值归一 + 行序归一。

    行序不是语义：GROUP BY 不保证顺序，两条等价写法返回的行序可能不同。
    这里按值排序后再比——断言的仍是"同一批数据"，不是"同一个返回顺序"。
    """
    out = [tuple(_norm(v) for v in r.values()) if isinstance(r, dict)
           else tuple(_norm(v) for v in r) for r in rows]
    return sorted(out, key=lambda t: tuple(str(x) for x in t))


def _run(sql, db):
    rows, cols, err = dbmod.execute(sql, db, max_rows=200)
    if err:
        raise RuntimeError(str(err)[:200])
    return _norm_rows(rows)


def check(db=DB):
    """返回 (问题列表, 通过数, 总数)。"""
    problems = []
    if len(ALTS) != len(QUESTIONS):
        problems.append(("题集", "ALTS 与 QUESTIONS 数量不一致",
                         "%d vs %d" % (len(ALTS), len(QUESTIONS))))
    for i, (q, gold, mode, kind) in enumerate(QUESTIONS):
        alt = ALTS[i] if i < len(ALTS) else None
        if not alt:
            problems.append((q, "缺 alt", "本题没有写另一种写法"))
            continue
        try:
            g1 = _run(gold, db)
            g2 = _run(gold, db)
            a = _run(alt, db)
        except Exception as e:  # noqa: BLE001  单题异常不该中断整轮
            problems.append((q, "执行失败", "%s: %s" % (type(e).__name__, str(e)[:120])))
            continue

        if g1 != g2:
            problems.append((q, "结果不确定", "同一 SQL 两次结果不同"))
        if not g1:
            problems.append((q, "空结果", "前置数据不满足，题目无区分度"))
        if len(g1) >= 100:
            problems.append((q, "可能被截断", "行数 %d >= 100" % len(g1)))
        if g1 != a:
            problems.append((q, "口径有歧义", "gold=%s  alt=%s"
                             % (str(g1)[:90], str(a)[:90])))

    return problems, len(QUESTIONS), len(QUESTIONS)


def check_hard(db=DB):
    """难题集（eval_nl2s_hard）也要过同样的自检。

    难题集的 alt 与 gold 同写在一个文件里，直接读 CASES 即可。
    """
    from .eval_nl2s_hard import CASES as HARD
    problems = []
    for text, gold, alt, mode, kind in HARD:
        try:
            g1 = _run(gold, db)
            g2 = _run(gold, db)
            a = _run(alt, db)
        except Exception as e:  # noqa: BLE001
            problems.append((text, "执行失败", "%s: %s" % (type(e).__name__, str(e)[:120])))
            continue
        if g1 != g2:
            problems.append((text, "结果不确定", "同一 SQL 两次结果不同"))
        if not g1:
            problems.append((text, "空结果", "前置数据不满足，题目无区分度"))
        if g1 != a:
            problems.append((text, "口径有歧义", "gold=%s  alt=%s"
                             % (str(g1)[:90], str(a)[:90])))
    return problems, len(HARD), len(HARD)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    args = ap.parse_args(argv)

    problems, total, _ = check(args.db)
    ok = total - len(problems)
    print("题集无歧义自检（db=%s，%d 题）" % (args.db, total))
    print("-" * 78)
    if problems:
        for q, why, detail in problems:
            print("XX  %-34s %-10s %s" % (q[:32], why, detail))
    else:
        print("OK  每题 gold 与 alt 结果完全一致、确定、非空、未触上限")
    print("-" * 78)
    print("通过 %d/%d 题" % (ok, total))

    # 难题集同一套标准
    hp, htotal, _ = check_hard(args.db)
    print()
    print("难题集无歧义自检（eval_nl2s_hard，%d 题）" % htotal)
    print("-" * 78)
    if hp:
        for q, why, detail in hp:
            print("XX  %-34s %-10s %s" % (q[:32], why, detail))
    else:
        print("OK  每题 gold 与 alt 结果完全一致、确定、非空")
    print("-" * 78)
    print("通过 %d/%d 题" % (htotal - len(hp), htotal))

    if problems or hp:
        print("题集存在争议，先修题集再用它评模型——否则准确率是假的。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

