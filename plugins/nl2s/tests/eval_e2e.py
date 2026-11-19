# -*- coding: utf-8 -*-
"""nl2s 端到端验收：真实连 MySQL、真实调云端 DeepSeek-V3。

    python -m plugins.nl2s.tests.eval_e2e

每题记录：选中表 / prompt 字符数 / 选表耗时 / 生成耗时 / SQL 是否执行成功。
结果同时写 tests/eval_result.json 供汇报引用。
"""
import json
import os
import time
import traceback

from .. import plugin

DB = "excel_import"
_HERE = os.path.dirname(os.path.abspath(__file__))          # plugins/nl2s/tests
_AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))  # agent-plugins/
CATALOG = (os.environ.get("CATALOG_DIR")
           or os.path.join(_AGENT_ROOT, "data", "catalog"))

QUESTIONS = [
    # (问题, 覆盖类型)
    ("一共有多少个客户", "单表聚合"),
    ("每个城市的订单数", "多表 JOIN"),
    ("2026年1月下的订单有多少", "时间过滤"),
    ("一级分类下各有多少商品", "分类层级"),
    ("所有订单的实付金额总和是多少", "金额口径"),
    ("销售额最高的前5个商品", "排序取前N"),
    ("各个快递公司发货了多少单", "单表聚合"),
    ("退款金额最多的订单", "排序取前N"),
    ("评分低于3分的评价有多少条", "条件过滤"),
    ("使用支付宝支付的订单金额合计", "多表 JOIN"),
    ("平均客单价是多少", "金额口径 + 术语表"),
    ("退货率最高的商品", "比率 + 术语表"),
]


def run_one(q, kind):
    ctx = {"data_dir": os.path.join(_AGENT_ROOT, "data"),
           "catalog_dir": CATALOG, "timeout_s": 120, "dry_run": False}
    t0 = time.time()
    env = plugin.run({"db": DB, "question": q, "max_rows": 100}, ctx)
    elapsed = int((time.time() - t0) * 1000)
    d = env.get("data") or {}
    meta = env.get("meta") or {}
    stages = meta.get("stages") or {}
    return {
        "question": q,
        "kind": kind,
        "ok": bool(env.get("ok")),
        "error_code": (env.get("error") or {}).get("code"),
        "error_msg": (env.get("error") or {}).get("message", "")[:160],
        "tables": d.get("table_used") or meta.get("tables") or [],
        "prompt_chars": d.get("prompt_chars") or meta.get("prompt_chars") or 0,
        "select_ms": d.get("select_ms") if d else stages.get("select_ms", 0),
        "gen_ms": d.get("gen_ms") if d else stages.get("gen_ms", 0),
        "repairs": d.get("repairs", 0),
        "sql": d.get("sql", ""),
        "row_count": d.get("row_count", 0),
        "elapsed_ms": elapsed,
    }


def main():
    rows = []
    for q, kind in QUESTIONS:
        try:
            r = run_one(q, kind)
        except Exception:
            traceback.print_exc()
            r = {"question": q, "kind": kind, "ok": False, "error_code": "EXCEPTION",
                 "tables": [], "prompt_chars": 0, "select_ms": 0, "gen_ms": 0,
                 "sql": "", "row_count": 0, "repairs": 0, "elapsed_ms": 0}
        rows.append(r)
        flag = "OK " if r["ok"] else "XX "
        print("%s %-24s %-30s prompt=%-5s sel=%-4s gen=%-5s rows=%-4s %s"
              % (flag, q[:24], ",".join(r["tables"])[:30], r["prompt_chars"],
                 r["select_ms"], r["gen_ms"], r["row_count"],
                 r["sql"][:80] if r["ok"] else (r["error_code"] or "")))
        if not r["ok"]:
            print("     错误: %s" % r.get("error_msg", ""))

    n = len(rows)
    succ = sum(1 for r in rows if r["ok"])
    ps = [r["prompt_chars"] for r in rows if r["prompt_chars"]]
    ss = [r["select_ms"] for r in rows if r["select_ms"] is not None]
    gs = [r["gen_ms"] for r in rows if r["gen_ms"]]
    print()
    print("=" * 92)
    print("执行成功: %d/%d = %.1f%%" % (succ, n, succ * 100.0 / n))
    if ps:
        print("prompt 字符: 平均 %.0f  最大 %d  超 2000 的 %d 题"
              % (sum(ps) / len(ps), max(ps), sum(1 for c in ps if c > 2000)))
    if ss:
        print("选表耗时: 平均 %.1fms  最大 %dms  超 200ms 的 %d 题"
              % (sum(ss) / float(len(ss)), max(ss), sum(1 for c in ss if c > 200)))
    if gs:
        print("生成耗时: 平均 %.2fs  最大 %.2fs"
              % (sum(gs) / 1000.0 / len(gs), max(gs) / 1000.0))
    print("纠错触发: %d 题" % sum(1 for r in rows if r["repairs"]))

    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eval_result.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"db": DB, "n": n, "success": succ, "rows": rows},
                  f, ensure_ascii=False, indent=2)
    print("结果已写入 %s" % out)
    return 0 if succ >= 8 else 1


if __name__ == "__main__":
    raise SystemExit(main())
