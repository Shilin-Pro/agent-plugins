# -*- coding: utf-8 -*-
"""T27 快路径 registry 对照（V1.1 §4.4 / P0-3b，db 组）。

口径：同一批 approved 指标问题，分别以 NL2S_METRICS_SOURCE=raw（旧基线）与
compiled（编译产物）调用 metrics.try_answer，比较 **SQL 与执行结果**。
产物由同一份语义 JSON 编译而来，理论零差异；任何 SQL/结果差异都是
"无法解释的行为变化"，阻断发布（V1.1 §4.4 第 4 条）。

覆盖：eval_metrics_200 中 approved 指标（paid_sales / refund_amount）的
全部场景问法（20 场景中属于这两个指标的部分，5 问法 × 场景），
覆盖标量/维度/过滤/时间四类渲染路径。

跑法：
    python -m plugins.nl2s.tests.t27_fastpath_compare
    python -m plugins.nl2s.tests.t27_fastpath_compare --json results/runs/t27-<date>.json
"""
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from plugins.nl2s import db as dbmod          # noqa: E402
from plugins.nl2s import metrics              # noqa: E402
from plugins.nl2s import semantics_registry as reg  # noqa: E402
from plugins.nl2s.tests import eval_metrics_200 as EM  # noqa: E402

DB = "excel_import"


def _canon(v):
    if isinstance(v, float):
        return round(v, 2)
    return v


def _rows_canon(rows):
    out = []
    for r in rows or []:
        out.append(tuple(sorted((str(k), _canon(v)) for k, v in (r or {}).items())))
    return sorted(out)


def _sql_norm(sql):
    return " ".join(str(sql or "").split())


def _run(question, source, anchor_dt):
    os.environ["NL2S_METRICS_SOURCE"] = source
    t0 = time.time()
    r = metrics.try_answer(question, DB, anchor_dt=anchor_dt)
    return {"result": r, "elapsed_ms": round((time.time() - t0) * 1000, 1)}


def _answer_sql(r):
    return (r or {}).get("sql") if r else None


def compare_one(question, anchor_dt):
    raw = _run(question, "raw", anchor_dt)
    comp = _run(question, "compiled", anchor_dt)
    r1, r2 = raw["result"], comp["result"]
    if r1 is None or r2 is None:
        return {"question": question,
                "status": "diff" if (r1 is None) != (r2 is None) else "both_skipped",
                "kind": "none_vs_result" if (r1 is None) != (r2 is None) else "skip"}
    if "skip" in r1 or "skip" in r2:
        same = ("skip" in r1 and "skip" in r2
                and r1.get("metric") == r2.get("metric"))
        return {"question": question, "status": "equal" if same else "diff",
                "kind": "skip_mismatch",
                "raw": r1, "compiled": r2}
    if _sql_norm(r1.get("sql")) != _sql_norm(r2.get("sql")):
        return {"question": question, "status": "diff", "kind": "sql_mismatch",
                "raw_sql": r1.get("sql"), "compiled_sql": r2.get("sql")}
    if (r1.get("metric") != r2.get("metric")
            or r1.get("dims") != r2.get("dims")
            or r1.get("filters") != r2.get("filters")):
        return {"question": question, "status": "diff", "kind": "shape_mismatch",
                "raw": {k: r1.get(k) for k in ("metric", "dims", "filters")},
                "compiled": {k: r2.get(k) for k in ("metric", "dims", "filters")}}
    rows_a, cols_a, err_a = dbmod.execute(r1["sql"], DB, 200)
    rows_b, cols_b, err_b = dbmod.execute(r2["sql"], DB, 200)
    if err_a or err_b:
        return {"question": question, "status": "diff", "kind": "exec_error",
                "err_raw": err_a, "err_compiled": err_b}
    if _rows_canon(rows_a) != _rows_canon(rows_b):
        return {"question": question, "status": "diff", "kind": "rows_mismatch",
                "raw_rows": len(rows_a), "compiled_rows": len(rows_b)}
    return {"question": question, "status": "equal", "kind": "sql_and_rows",
            "sql": r1.get("sql"), "metric": r1.get("metric"),
            "rows": len(rows_a)}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    a = ap.parse_args(argv)

    approved = {m["key"] for m in reg.get_approved_metrics(DB)}
    assert approved, "没有 approved 指标——先跑 P0-3a 编译"

    from datetime import datetime
    anchor_dt = datetime(2026, 6, 1, 0, 0, 0)   # 固定锚点，避免依赖 DB 现状
    questions = []
    for idx, (key, _dims, _filters, qs, _gsql, _mode) in enumerate(EM.SCENARIOS):
        if key in approved:
            for q in qs:
                questions.append({"scenario": idx, "metric": key, "question": q})

    rows = []
    for item in questions:
        rec = compare_one(item["question"], anchor_dt)
        rec.update({"scenario": item["scenario"], "expected_metric": item["metric"]})
        rows.append(rec)
        flag = "OK " if rec["status"] == "equal" else "XX "
        print("%s %-10s %s" % (flag, rec.get("kind"), item["question"][:40]))

    diffs = [r for r in rows if r["status"] == "diff"]
    coverage = {}
    for r in rows:
        m = r.get("expected_metric")
        d = coverage.setdefault(m, {"total": 0, "equal": 0})
        d["total"] += 1
        d["equal"] += 1 if r["status"] == "equal" else 0
    out = {"kind": "t27-fastpath-compare", "date": time.strftime("%Y-%m-%d %H:%M"),
           "db": DB, "approved": sorted(approved), "total": len(rows),
           "equal": len(rows) - len(diffs), "diffs": len(diffs),
           "coverage": coverage, "rows": rows}
    if a.json:
        os.makedirs(os.path.dirname(os.path.abspath(a.json)), exist_ok=True)
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        print("written", a.json)
    print("\nT27：%d 题，零差异 %d，差异 %d（approved=%s）"
          % (len(rows), len(rows) - len(diffs), len(diffs), "/".join(sorted(approved))))
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
