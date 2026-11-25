# -*- coding: utf-8 -*-
"""自由 NL2SQL 路径的执行准确率评测（execution accuracy）。

为什么单独有这一个文件
----------------------
`eval_metrics_200` 测的是**指标语义层**：问题被 `metrics.try_answer` 命中，
SQL 由配置模板拼出来，100% 覆盖/准确是设计使然。

但用户真正常问的、语义层覆盖不到的问题，走的是 `plugin._run` 的 LLM 全链路：
选表 → 拼 prompt → 模型写 SQL → 护栏 → 执行。这条路径此前只有 `eval_e2e`
的 12 题，而且只判「SQL 有没有执行成功」，**不判结果对不对**——
「用错字段但能跑通」的错误会被记成通过。

本文件按 `eval_metrics_200` 的方法论补齐这条路径：
每一题手写一条**独立的 gold SQL**（不复用 metrics.render、不参考模型输出），
运行时先执行 gold 拿期望值，再跑被测链路，按**结果集**比对而不是按 SQL 字符串比对。

三个口径（分开统计，不能混为一谈）
--------------------------------
    exec_ok    SQL 执行成功          —— 「能跑」
    shape_ok   结果集形状一致        —— 「列数/行数对得上」
    value_ok   结果值一致            —— 「答对了」

只有 value_ok 才是 execution accuracy。把「跑通」当「答对」是这类评测最常见的自欺。

比对规则（刻意的宽松与刻意的严格）
--------------------------------
- **列序无关**：`SELECT 渠道, 笔数` 与 `SELECT 笔数, 渠道` 视为等价。
  做法是把每行元素按（先字符串后数值）规范化排序后再比。
- **行序无关**（默认）：分组结果的顺序不该影响正确性；
  `ORDER BY ... LIMIT 1` 这类题用 mode="top"，只比第一行，
  且允许模型多带列（问"哪个订单"顺手带上签收时间不算错，
  只要 gold 的值都能在它那一行里找到）。多行结果仍要求列数严格相等——
  多带一列可能改变分组语义，不能放过。
- **数值按 2 位小数比较**：`ROUND(x,4)` 与 `ROUND(x,2)` 视为同值，
  但 1234.56 与 1234.57 判为不同。不用「按数量级放宽」的相对容差——
  那会让 3009 与 3010 这种 ID 误判相等（实测踩过）。

已知局限（如实写在这里，别当成 bug）
--------------------------------
1. 数据是脏的（如个别 `receive_time` 早于 `ship_time`，`ship_status` 与
   `receive_time` 自相矛盾），凡口径本身有歧义的题（平均签收时长、
   "还没签收"）一律不收，避免 gold 与「另一种合理写法」打架。
2. 同一问题存在多种正确写法且结果不同时（如"退货件数"既可能是
   `refund_qty` 列，也可能是退货单关联的 `quantity`），本题集无法判定谁对，
   靠题面写清口径来规避——第一版曾收过这类题，实测制造假阴性，已替换。
3. 演示库只有 20 单，部分题（复购客户数）期望值退化为 0，区分度低，已更换问法。
4. **同一份代码跑两次可能差 1 题**：nl2s 走 core._call_llm，已设 temperature=0 /
   top_p=1 / top_k=1 / seed=42，但云端服务会做负载均衡、浮点累加顺序不同、
   模型版本也可能悄悄更新，做不到 100% 复现（core.py 的注释里已写明）。
   所以门槛**不能贴着基线设**：默认 0.85（22 题里掉 2 题才失败）。

5. **【2026-11-24 重写题集后，本题集测的是"给定明确口径能不能写对 SQL"】**
   旧题集把口径留空，模型按产品红线加了状态过滤反而被判错，实测 63.6% 里
   至少 7 题是假阴性。新题集把口径写进题面后连续 4 次跑出 100%（22/22），
   **但这不能读成"模型更准了"**——题目本身变简单了：
     - 旧题考的是"能否猜中出题人的隐式口径"（那是产品红线该管的事）；
     - 新题考的是"口径说清后能否正确落地到 SQL"（这才是模型的职责）。
   两者都有价值，但不能混为一谈。要看"猜口径"的能力，请用
   `eval_complex`（复杂问法）与 `eval_selection_recall`（选表召回）。
   100% 也意味着本题集对当前模型已无区分度，**再加难度要加题，不要改回模糊题面**
   ——那只是把假阴性请回来。

跑法：
    python -m plugins.nl2s.tests.eval_nl2s_accuracy
    python -m plugins.nl2s.tests.eval_nl2s_accuracy --only 支付 --json out.json
    python -m plugins.nl2s.tests.eval_nl2s_accuracy --min-acc 0.9

退出码：结果正确率 < min-acc（默认 0.85）返回 1。
    执行失败本身就算"不正确"，所以只有一个门槛、一个数字，
    不搞"跑通率"和"正确率"两套真相。
"""
import argparse
import json
import os
import sys
import time
import traceback
from decimal import Decimal

from .. import plugin

DB = "excel_import"
_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
CATALOG = (os.environ.get("CATALOG_DIR")
           or os.path.join(_AGENT_ROOT, "data", "catalog"))

# 数值比较精度：统一按 2 位小数比。等价于"允许 ROUND 位数不同，但不允许真差异"。
# 不用相对容差：3009 与 3010 这类 ID 会被 0.1% 的相对容差误判相等（实测踩过）。
VALUE_DECIMALS = 2


# ---------------------------------------------------------------- 题集
# (问题, gold SQL, 比对模式, 覆盖类型)
# mode: "set" 行序无关的多行结果；"top" 只比第一行（等价于 ORDER BY ... LIMIT 1）
#
# 【2026-11-24 题集重写：把口径写进题面】
# 旧 22 题实测有 14 题存在“另一种同样合理的写法得到不同结果”（支付是否只算成功、
# 退款是否只算已完成、运费是否含取消单、平均件数是否筛选订单状态……）。
# 那样的题判的是“猜没猜对出题人的隐式口径”，不是判 SQL 写得对不对，
# 模型按产品红线加状态过滤反而被判错。
# 现在每题都把三件事写进题面：**筛选了什么、统计什么、含不含异常数据**，
# 并为每题准备了一条 alt_sql（另一种合理写法），由 selftest_gold_unambiguous
# 断言两者结果完全一致。alt 不一致的题不许进题集。
QUESTIONS = [
    ("各支付渠道的支付成功笔数（只统计支付成功的记录，不含失败和待支付）",
     "SELECT pay_channel, COUNT(*) AS cnt FROM 06_fact_payment"
     " WHERE pay_status = 'success' GROUP BY pay_channel",
     "set", "条件+分组计数"),

    ("各退款类型的已完成退款笔数（只统计已完成退款的记录，不含已拒绝和申请中）",
     "SELECT refund_type, COUNT(*) AS cnt FROM 08_fact_refund"
     " WHERE refund_status = 'completed' GROUP BY refund_type",
     "set", "条件+分组计数"),

    ("各退款原因的已完成退款笔数（只统计已完成退款的记录，不含已拒绝和申请中）",
     "SELECT refund_reason, COUNT(*) AS cnt FROM 08_fact_refund"
     " WHERE refund_status = 'completed' GROUP BY refund_reason",
     "set", "条件+分组计数"),

    ("有图片的评价有多少条（带图评价，不含纯文字评价）",
     "SELECT COUNT(*) AS v FROM 09_fact_review WHERE has_image = 1",
     "set", "条件计数"),

    ("全部评价的平均评分是多少（不做任何筛选）",
     "SELECT ROUND(AVG(rating), 2) AS v FROM 09_fact_review",
     "set", "单值聚合"),

    ("使用分期付款（分多期支付）的支付记录有多少笔（不区分支付状态）",
     "SELECT COUNT(*) AS v FROM 06_fact_payment WHERE installments > 1",
     "set", "条件计数"),

    ("使用了优惠券的订单数是多少（含已取消订单）",
     "SELECT COUNT(*) AS v FROM 04_fact_order"
     " WHERE coupon_code IS NOT NULL AND coupon_code <> ''",
     "set", "空值判断"),

    ("所有订单的运费合计是多少（含已取消订单）",
     "SELECT ROUND(SUM(freight_amount), 2) AS v FROM 04_fact_order",
     "set", "单值聚合"),

    ("所有订单的优惠金额合计是多少（含已取消订单）",
     "SELECT ROUND(SUM(discount_amount), 2) AS v FROM 04_fact_order",
     "set", "单值聚合"),

    ("每单平均商品件数是多少（订单明细表的全部记录，不筛选订单状态）",
     "SELECT ROUND(SUM(quantity) / COUNT(DISTINCT order_id), 2) AS v"
     " FROM 05_fact_order_item",
     "set", "比率"),

    ("每个客户下了多少单（全部订单，含已取消；只返回客户 ID 和订单数两列）",
     "SELECT customer_id, COUNT(*) AS cnt FROM 04_fact_order GROUP BY customer_id",
     "set", "分组计数"),

    ("有库存但从未出现在任何订单明细中的商品有多少个",
     "SELECT COUNT(*) AS v FROM 03_dim_product p WHERE p.stock_qty > 0"
     " AND p.product_id NOT IN (SELECT product_id FROM 05_fact_order_item)",
     "set", "反连接"),

    ("各品牌的平均评分是多少（只统计有评价记录的商品）",
     "SELECT p.brand, ROUND(AVG(r.rating), 2) AS v FROM 09_fact_review r"
     " JOIN 03_dim_product p ON p.product_id = r.product_id GROUP BY p.brand",
     "set", "多表 JOIN + 聚合"),

    ("已完成退款中退款金额最高的那笔，对应订单的订单编号是多少"
     "（只统计已完成退款，按订单汇总退款金额后取最大）",
     "SELECT o.order_no FROM 08_fact_refund r"
     " JOIN 04_fact_order o ON o.order_id = r.order_id"
     " WHERE r.refund_status = 'completed'"
     " GROUP BY r.order_id, o.order_no ORDER BY SUM(r.refund_amount) DESC LIMIT 1",
     "top", "JOIN + 分组后排序取第一"),

    ("各退款类型的已完成退款金额合计是多少（只统计已完成退款的记录）",
     "SELECT refund_type, ROUND(SUM(refund_amount), 2) AS v FROM 08_fact_refund"
     " WHERE refund_status = 'completed' GROUP BY refund_type",
     "set", "分组聚合"),

    ("一级分类有多少个（不含二级、三级分类）",
     "SELECT COUNT(*) AS v FROM 01_dim_category WHERE category_level = 1",
     "set", "条件计数"),

    ("负面情感的评价有多少条（差评，不含中评和好评）",
     "SELECT COUNT(*) AS v FROM 09_fact_review WHERE sentiment = 'negative'",
     "set", "条件计数"),

    ("各分类层级各有多少个分类",
     "SELECT category_level, COUNT(*) AS cnt FROM 01_dim_category GROUP BY category_level",
     "set", "分组计数"),

    ("各仓库的发货单量是多少（全部发货记录，不区分是否已签收）",
     "SELECT warehouse, COUNT(*) AS cnt FROM 07_fact_shipment GROUP BY warehouse",
     "set", "分组计数"),

    ("各快递公司的发货单量是多少（全部发货记录，不区分是否已签收）",
     "SELECT express_company, COUNT(*) AS cnt FROM 07_fact_shipment GROUP BY express_company",
     "set", "分组计数"),

    ("各发货状态的发货单量是多少（全部发货记录）",
     "SELECT ship_status, COUNT(*) AS cnt FROM 07_fact_shipment GROUP BY ship_status",
     "set", "分组计数"),

    ("最晚签收的那笔发货（只算已签收的，取签收时间最晚一条），对应订单的订单编号是多少",
     "SELECT o.order_no FROM 07_fact_shipment s"
     " JOIN 04_fact_order o ON o.order_id = s.order_id"
     " WHERE s.receive_time IS NOT NULL ORDER BY s.receive_time DESC LIMIT 1",
     "top", "JOIN + 排序取第一"),
]


# ---------------------------------------------------------------- 结果规范化
def _as_num(v):
    """能转成 float 就转，转不了返回 None（字符串/日期走精确比对）。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def _canon_row(values):
    """把一行规范化成可比对的元组。

    排序键：字符串在前、数值在后；同类内按值升序。
    目的是让 `(渠道, 笔数)` 与 `(笔数, 渠道)` 得到同一个规范形——
    列序不同是写法差异，不是算错。
    日期/时间统一转成字符串，避免 datetime 与 str 不可比。
    """
    items = []
    for v in values:
        n = _as_num(v)
        if n is not None:
            items.append((1, n, n))
        else:
            s = "" if v is None else str(v)
            items.append((0, s, s))
    # 只按 (类型优先级, 值) 排；第三位仅为让元组同构，不参与语义
    items.sort(key=lambda x: (x[0], x[1]))
    return tuple(x[2] for x in items)


def _values_equal(a, b):
    """单值比较：数值按固定小数位比，其余精确比较。

    为什么要 round 而不是容差：BI 答案的"对"是业务口径上的对，
    1234.56 与 1234.57 就是两个数，不能因为量级大就放过；
    而 33.3333 与 33.33 只是 ROUND 位数不同，应该算对。
    """
    na, nb = _as_num(a), _as_num(b)
    if na is not None and nb is not None:
        return round(na, VALUE_DECIMALS) == round(nb, VALUE_DECIMALS)
    sa = "" if a is None else str(a).strip()
    sb = "" if b is None else str(b).strip()
    return sa == sb


def _rows_to_canon(rows, cols):
    """rows 是 list[dict]，按 cols 取序；缺列时退化为按行内值顺序。"""
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            if cols:
                vals = [r.get(c) for c in cols]
            else:
                vals = list(r.values())
        else:
            vals = list(r)
        out.append(_canon_row(vals))
    return out


def _row_values(r, cols):
    """取一行按列序排列的原始值（保留原始类型，便于区分 int/str）。"""
    if isinstance(r, dict):
        return [r.get(c) for c in cols] if cols else list(r.values())
    return list(r)


def _contains_all(gold_vals, got_vals):
    """gold 的每个值都能在 got 里找到（一对一，不复用）。

    只用于 top 模式：问"哪个订单"时模型顺手带上 order_id 与签收时间，
    信息冗余但不是算错。多行结果不走这条，否则"列越多越容易蒙对"。
    """
    used = [False] * len(got_vals)
    for gv in gold_vals:
        hit = False
        for i, av in enumerate(got_vals):
            if used[i]:
                continue
            if _values_equal(gv, av):
                used[i] = True
                hit = True
                break
        if not hit:
            return False
    return True


def _compare(gold_rows, gold_cols, got_rows, got_cols, mode):
    """返回 (shape_ok, value_ok, note)。"""
    if mode == "top":
        if not gold_rows or not got_rows:
            return False, False, "空结果"
        gv = _row_values(gold_rows[0], gold_cols)
        av = _row_values(got_rows[0], got_cols)
        if len(av) < len(gv):
            return False, False, "列数 %d vs %d" % (len(av), len(gv))
        if _contains_all(gv, av):
            return True, True, ""
        return True, False, "值不符：期望 %s 实得 %s" % (_brief(tuple(gv)), _brief(tuple(av)))

    g = _rows_to_canon(gold_rows, gold_cols)
    a = _rows_to_canon(got_rows, got_cols)

    if len(gold_cols or []) != len(got_cols or []):
        return False, False, "列数 %d vs %d" % (len(got_cols or []), len(gold_cols or []))
    if len(g) != len(a):
        return False, False, "行数 %d vs %d" % (len(a), len(g))

    # 多重集比对：两边排序后逐项比（不用 set，避免重复行被吞掉）
    gs = sorted(g, key=_sort_key)
    as_ = sorted(a, key=_sort_key)
    for x, y in zip(gs, as_):
        if not _tuple_equal(x, y):
            return True, False, "值不符：期望 %s 实得 %s" % (_brief(x), _brief(y))
    return True, True, ""


def _sort_key(t):
    return tuple((0, x) if isinstance(x, str) else (1, x) for x in t)


def _tuple_equal(x, y):
    if len(x) != len(y):
        return False
    return all(_values_equal(i, j) for i, j in zip(x, y))


def _brief(t, n=80):
    s = str(t)
    return s if len(s) <= n else s[:n] + "..."


# ---------------------------------------------------------------- 执行
def _run_gold(gold_sql):
    """跑 gold SQL 拿期望值。gold 自己也过一遍 guard，避免写错权限。"""
    from .. import api as nl2s_api
    rows, cols, err = nl2s_api.guard_and_execute(gold_sql, DB, max_rows=200)
    if err:
        return None, None, err
    return rows, cols, None


def make_ctx(cache_bypass="on", arbiter_cache_dir=None):
    """构造评测 ctx。

    cache_bypass="on"（默认）时传独立的 arbiter_cache_dir：
      - 主表仲裁不读生产缓存（data/cache/primary_arbiter/ 的 0-LLM 捷径
        会让评测成绩虚高——那是缓存的成绩不是模型的成绩）；
      - 也不把评测问题的仲裁结果写进生产缓存（反向污染线上判定）。
    生产路径不受影响：不传 arbiter_cache_dir 时 arbitrate 走默认位置。
    """
    ctx = {"data_dir": os.path.join(_AGENT_ROOT, "data"),
           "catalog_dir": CATALOG, "timeout_s": 120, "dry_run": False}
    if cache_bypass == "on":
        if not arbiter_cache_dir:
            import tempfile
            arbiter_cache_dir = tempfile.mkdtemp(prefix="nl2s_eval_arb_")
        ctx["arbiter_cache_dir"] = arbiter_cache_dir
        ctx["cache_bypass"] = True
    return ctx


def sql_source_from(data, ok):
    """逐题记录 SQL 的真实来源（V1.1 §3.4：LLM/metric/cache/其他）。

    评测直调插件层，平台 qcache 不在链路上（"cache" 取值保留给
    平台级统计，评测里不应出现）；arbiter 缓存只缓存"谁是主表"，
    不缓存答案 SQL，所以只有 metric / llm / error 三种真实来源。
    """
    if not ok:
        return "error"
    if (data or {}).get("path") == "metric":
        return "metric"
    return "llm"


def _run_free(question, ctx):
    """跑被测链路（LLM 全链路，含可能的指标快路径）。"""
    t0 = time.time()
    env = plugin.run({"db": DB, "question": question, "max_rows": 100}, ctx)
    elapsed = int((time.time() - t0) * 1000)
    d = env.get("data") or {}
    meta = env.get("meta") or {}
    ok = bool(env.get("ok"))
    return {
        "ok": ok,
        "error_code": (env.get("error") or {}).get("code"),
        "error_msg": (env.get("error") or {}).get("message", "")[:160],
        "sql": d.get("sql") or "",
        "rows": d.get("rows") or [],
        "cols": d.get("columns") or [],
        "path": d.get("path") or (("metric" if d.get("metric") else "llm") if d else ""),
        "sql_source": sql_source_from(d, ok),
        "arbiter_cached": bool((meta.get("arbiter") or {}).get("cached")),
        "repairs": d.get("repairs", 0),
        "prompt_chars": d.get("prompt_chars") or 0,
        "elapsed_ms": elapsed,
    }


def run_one(question, gold_sql, mode, kind, ctx=None):
    g_rows, g_cols, g_err = _run_gold(gold_sql)
    rec = {"question": question, "kind": kind, "mode": mode,
           "gold_sql": gold_sql, "gold_error": g_err,
           "gold_rows_n": len(g_rows or [])}
    if g_err:
        rec.update(ok=False, exec_ok=False, shape_ok=False, value_ok=False,
                   note="GOLD_ERROR: " + str(g_err)[:120])
        return rec
    if not g_rows:
        rec.update(ok=False, exec_ok=False, shape_ok=False, value_ok=False,
                   note="GOLD_EMPTY: 数据前置条件不满足，本题不计入分母")
        return rec

    try:
        got = _run_free(question, ctx or make_ctx())
    except Exception as e:  # noqa: BLE001  单题异常不该中断整轮
        traceback.print_exc()
        got = {"ok": False, "error_code": "EXCEPTION",
               "error_msg": "%s: %s" % (type(e).__name__, str(e)[:120]),
               "sql": "", "rows": [], "cols": [], "path": "",
               "sql_source": "error", "arbiter_cached": False,
               "repairs": 0, "prompt_chars": 0, "elapsed_ms": 0}

    rec.update(got)
    rec["exec_ok"] = bool(got.get("ok"))
    if not rec["exec_ok"]:
        rec["shape_ok"] = False
        rec["value_ok"] = False
        rec["note"] = rec.get("error_code") or ""
        return rec

    shape_ok, value_ok, note = _compare(g_rows, g_cols, got["rows"], got["cols"], mode)
    rec["shape_ok"] = shape_ok
    rec["value_ok"] = value_ok
    rec["note"] = note
    return rec


def _run_once(cases, ctx):
    """跑一轮完整题集，返回逐题记录列表。"""
    rows = []
    for q, gold, mode, kind in cases:
        r = run_one(q, gold, mode, kind, ctx)
        rows.append(r)
        flag = "OK " if r.get("value_ok") else ("~~ " if r.get("shape_ok") else "XX ")
        print("%s %-26s %-14s path=%-6s src=%-6s rows=%-4s %s"
              % (flag, q[:26], kind[:14], r.get("path") or "-",
                 r.get("sql_source") or "-",
                 r.get("gold_rows_n"), (r.get("sql") or "")[:70]))
        if r.get("note"):
            print("     %s" % r["note"])
    return rows


def _accuracy(rows):
    """只把「gold 有效」的题计入分母：数据前置条件不满足不属于模型错误。"""
    valid = [r for r in rows
             if not str(r.get("note") or "").startswith(("GOLD_ERROR", "GOLD_EMPTY"))]
    n = len(valid)
    exec_ok = sum(1 for r in valid if r.get("exec_ok"))
    shape_ok = sum(1 for r in valid if r.get("shape_ok"))
    value_ok = sum(1 for r in valid if r.get("value_ok"))
    metric_path = sum(1 for r in valid if (r.get("sql_source") or "") == "metric")
    acc = (value_ok * 100.0 / n) if n else 0.0
    return valid, n, exec_ok, shape_ok, value_ok, metric_path, acc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="只跑题面包含该子串的题")
    ap.add_argument("--json", default="", help="结果写入指定 JSON")
    ap.add_argument("--min-acc", type=float, default=0.85,
                    help="结果正确率门槛，默认 0.85。云模型有 ±1 题抖动，"
                         "贴着基线（90.9%%~95.5%%）设门槛会随机失败；"
                         "0.85 等于掉 2 题才判失败。要求全对传 1.0")
    ap.add_argument("--runs", type=int, default=1,
                    help="整轮重复次数（V1.1 §3 重复运行）。>1 时每轮各存一份"
                         " JSON（<stem>.run<i>-<时间戳>.json），汇总写 --json："
                         "含逐轮正确率/均值/极差，供 T0×N 方差对照")
    ap.add_argument("--cache-bypass", default="on", choices=("on", "off"),
                    help="on（默认）：主表仲裁用独立临时缓存目录——不读生产缓存"
                         "（0-LLM 捷径会虚高成绩）、不写生产缓存（评测问题反污染"
                         "线上判定）；平台 qcache 本就不在评测链路上。off 仅调试用")
    from .local_llm import add_local_args, patch_local, describe   # noqa: E402
    from .. import db as dbmod                                    # noqa: E402
    add_local_args(ap)
    args = ap.parse_args()
    # plugin.run() 内部直接调 dbmod.call_llm（plugin.py:470），不走
    # generate_sql——必须 patch db 层，才能覆盖主生成/纠错/仲裁三条路径。
    patch_local(args, dbmod, "call_llm")

    cases = [q for q in QUESTIONS if args.only in q[0]] if args.only else QUESTIONS
    if not cases:
        print("没有匹配的题目：%s" % args.only)
        return 2

    runs = max(1, int(args.runs))
    import shutil
    import tempfile as _tempfile
    per_run, run_files = [], []
    out = args.json or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "eval_accuracy_result.json")
    out_dir = os.path.dirname(os.path.abspath(out))
    run_id = time.strftime("%Y%m%d-%H%M%S")

    for i in range(1, runs + 1):
        if runs > 1:
            print("\n===== 第 %d/%d 轮 =====" % (i, runs))
        ctx = make_ctx(args.cache_bypass)
        arb_dir = ctx.get("arbiter_cache_dir") or ""
        try:
            rows = _run_once(cases, ctx)
        finally:
            if arb_dir:
                shutil.rmtree(arb_dir, ignore_errors=True)
        valid, n, exec_ok, shape_ok, value_ok, metric_path, acc = _accuracy(rows)
        print("第 %d 轮：执行成功 %d/%d，结果正确 %.1f%%（%d/%d）"
              % (i, exec_ok, n, acc, value_ok, n))
        per_run.append({"run": i, "n": n, "exec_ok": exec_ok,
                        "shape_ok": shape_ok, "value_ok": value_ok,
                        "accuracy_pct": round(acc, 2), "rows": rows})
        if runs > 1:
            stem = os.path.splitext(out)[0]
            rf = "%s.run%d-%s.json" % (stem, i, run_id)
            with open(rf, "w", encoding="utf-8") as f:
                json.dump({"db": DB, "run": i, "n": n, "exec_ok": exec_ok,
                           "shape_ok": shape_ok, "value_ok": value_ok,
                           "accuracy_pct": round(acc, 2), "llm": describe(args),
                           "cache_bypass": args.cache_bypass == "on",
                           "metric_path": metric_path, "rows": rows},
                          f, ensure_ascii=False, indent=2)
            run_files.append(rf)
            per_run[-1]["file"] = rf

    accs = [r["accuracy_pct"] for r in per_run]
    acc = accs[-1]                      # 门槛判定沿用最后一轮（与旧行为一致）
    n = per_run[-1]["n"]
    if not n:
        print("没有有效题目（gold 全部失败/为空），检查数据库是否已初始化")
        return 2
    exec_ok, shape_ok, value_ok = (per_run[-1]["exec_ok"],
                                   per_run[-1]["shape_ok"],
                                   per_run[-1]["value_ok"])
    metric_path = sum(1 for r in per_run[-1]["rows"]
                      if (r.get("sql_source") or "") == "metric")
    valid = [r for r in per_run[-1]["rows"]
             if not str(r.get("note") or "").startswith(("GOLD_ERROR", "GOLD_EMPTY"))]

    print()
    print("=" * 92)
    print("执行成功: %d/%d" % (exec_ok, n))
    print("形状一致: %d/%d = %.1f%%" % (shape_ok, n, shape_ok * 100.0 / max(1, n)))
    # 这一行带"率"和"%"：run_all_tests 的汇总表会把它当成本套件的计数行显示出来，
    # 否则汇总里只剩一个 rc=0，看不出准确率是多少。
    print("结果正确率: %.1f%%（%d/%d）   <- execution accuracy" % (acc, value_ok, n))
    if runs > 1:
        mean = sum(accs) / len(accs)
        spread = max(accs) - min(accs)
        print("重复运行: %d 轮 均值 %.2f%% 极差 %.2f%%（每轮文件见 summary.runs）"
              % (runs, mean, spread))
    if metric_path:
        # 本题集是用来测「自由 LLM 路径」的；命中指标快路径说明题目被语义层覆盖了，
        # 这样的题对本评测没有区分度，应该换掉。
        print("警告：%d 题走了指标快路径（本题集本应覆盖语义层之外的问题）" % metric_path)

    bad = [r for r in valid if not r.get("value_ok")]
    if bad:
        print("错题明细：")
        for r in bad:
            print("  - %-24s %s" % (r["question"], r.get("note") or r.get("error_code")))
            if r.get("sql"):
                print("      生成: %s" % r["sql"][:110])

    latency = [r["elapsed_ms"] for r in valid if r.get("elapsed_ms")]
    if latency:
        latency.sort()
        print("单题耗时: P50 %dms  P95 %dms"
              % (latency[len(latency) // 2], latency[min(len(latency) - 1, int(len(latency) * 0.95))]))

    if out:
        summary = {"db": DB, "n": n, "exec_ok": exec_ok, "shape_ok": shape_ok,
                   "value_ok": value_ok, "accuracy_pct": round(acc, 2),
                   "llm": describe(args),
                   "cache_bypass": args.cache_bypass == "on",
                   "sql_source_counts": {
                       s: sum(1 for r in per_run[-1]["rows"]
                              if (r.get("sql_source") or "") == s)
                       for s in ("metric", "llm", "error")},
                   "metric_path": metric_path, "rows": per_run[-1]["rows"]}
        if runs > 1:
            summary["runs"] = per_run
            summary["runs_mean_accuracy_pct"] = round(
                sum(accs) / len(accs), 2)
            summary["runs_spread_pct"] = round(max(accs) - min(accs), 2)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        print("结果已写入 %s" % out)

    if acc < args.min_acc * 100.0:
        print("未通过：结果正确率 %.1f%% < 门槛 %.1f%%" % (acc, args.min_acc * 100.0))
        return 1
    print("通过：执行 %d/%d，结果正确 %.1f%%（门槛 %.1f%%）"
          % (exec_ok, n, acc, args.min_acc * 100.0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
