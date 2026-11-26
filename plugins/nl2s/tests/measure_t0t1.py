# -*- coding: utf-8 -*-
"""T0/T1 基线测量（2026-11-25）。

测什么
------
- T0 = 提问 → 首个可用结果（指标快路径命中，或 SQL 首次跑出数）
- T1 = 提问 → 可信结果（四道检查 + verify 全过，含 replan 重试）
埋点在 plugins/nl2s/plugin.py：data 里的 t0_ms / t1_ms / t1_reason。

两条数据来源
------------
A. 历史回算：data/platform/platform.db 的 turn_trace（218 轮，2026-11-19~24）。
   只有整轮 elapsed_ms，**没有分段计时** → 只能回算"整轮耗时"，
   T0 用它近似（上界），T1 无法回算。这一点在输出里如实标注。
B. 真实实测：连真实 MySQL（.env 的 NL2S_DB_USER/PASSWORD）跑**不调 LLM**
   的指标快路径问法，取插件自报的 t0_ms/t1_ms。这是真数。

用法：
  python -m plugins.nl2s.tests.measure_t0t1 --out results/runs/t0t1-baseline-20261125.json
"""
import argparse
import json
import os
import sqlite3
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

DB = os.environ.get("T0T1_DB") or "excel_import"
# 指标快路径问法：命中语义层 synonyms，0 LLM、口径写死（最稳定的 T0 样本）
QUESTIONS = [
    "本月销售额", "各城市销售额", "各渠道订单数", "每个城市的订单数",
    "各品类销售额", "各地区销售额", "本周订单数", "本月订单数",
    "各渠道销售额", "各品牌销售额", "各城市订单数", "各品类订单数",
]


def _pct(xs, p):
    if not xs:
        return None
    s = sorted(xs)
    k = max(0, min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[k], 1)


def _stat(xs):
    xs = [x for x in xs if isinstance(x, (int, float)) and x >= 0]
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "p50": _pct(xs, 50), "p90": _pct(xs, 90),
            "p99": _pct(xs, 99), "min": round(min(xs), 1),
            "max": round(max(xs), 1), "mean": round(sum(xs) / len(xs), 1)}


def historical(db_path):
    """A. 历史回算：整轮 elapsed_ms（无分段，T0 近似）。"""
    if not os.path.exists(db_path):
        return {"available": False, "reason": "platform.db 不存在：%s" % db_path}
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT status, sql_source, plugin, elapsed_ms, llm_hops, error_code "
        "FROM turn_trace").fetchall()
    con.close()
    by_path = {}
    for r in rows:
        key = (r["sql_source"] or "none").strip() or "none"
        by_path.setdefault(key, []).append(r["elapsed_ms"] or 0)
    ok = [r for r in rows if r["status"] == "ok"]
    return {
        "available": True,
        "source": db_path,
        "note": ("turn_trace 只有整轮 elapsed_ms，没有分段计时："
                 "T0 用整轮耗时近似（上界），T1 无法回算，需实测补齐。"),
        "rows": len(rows),
        "status": {k: sum(1 for r in rows if r["status"] == k)
                    for k in ("ok", "error", "needs_confirm", "denied")},
        "elapsed_ms_all": _stat([r["elapsed_ms"] for r in rows]),
        "elapsed_ms_ok": _stat([r["elapsed_ms"] for r in ok]),
        "by_sql_source": {k: _stat(v) for k, v in sorted(by_path.items())},
        "t1_missing_ratio": round(
            sum(1 for r in rows if r["status"] != "ok") / max(1, len(rows)), 3),
    }


def measured(db, questions, timeout_s=90):
    """B. 真实实测：连库跑指标快路径，取插件自报 t0_ms/t1_ms。"""
    from plugins.nl2s import plugin as p
    # 2026-11-26 修复：catalog_dir 必须是 catalog 根目录（data/catalog），
    # 不能拼上 <db> 子目录——selector 读的是 <root>/<db>/_index.json，
    # 拼错会导致 LLM 路径全部 NO_SCHEMA_FOUND（指标快路径不读 catalog，
    # 所以早前快路径 T0×3 未暴露此问题）。与 eval_nl2s_accuracy.make_ctx 同口径。
    ctx = {"catalog_dir": os.path.join(_ROOT, "data", "catalog"),
           "data_dir": os.path.join(_ROOT, "data"),
           "timeout_s": timeout_s, "dry_run": False}
    t0s, t1s, rows_out = [], [], []
    for q in questions:
        t = time.time()
        try:
            r = p.run({"db": db, "question": q}, dict(ctx))
        except Exception as e:  # noqa: BLE001
            rows_out.append({"q": q, "ok": False, "error": "%s: %s" % (type(e).__name__, e)})
            continue
        d = (r.get("data") or {})
        t0, t1 = d.get("t0_ms"), d.get("t1_ms")
        wall = round((time.time() - t) * 1000, 1)
        if r.get("ok") and isinstance(t0, (int, float)):
            t0s.append(t0)
        if isinstance(t1, (int, float)):
            t1s.append(t1)
        rows_out.append({"q": q, "ok": bool(r.get("ok")),
                         "path": d.get("path") or d.get("metric") and "metric",
                         "t0_ms": t0, "t1_ms": t1,
                         "t1_reason": d.get("t1_reason") or "",
                         "wall_ms": wall,
                         "row_count": d.get("row_count")})
    return {
        "available": bool(rows_out),
        "db": db,
        "questions": len(questions),
        "note": "插件自报 t0_ms/t1_ms（真实执行，不调 LLM 的指标快路径）。",
        "t0_ms": _stat(t0s), "t1_ms": _stat(t1s),
        "coverage": {"t0": len(t0s), "t1": len(t1s), "total": len(rows_out)},
        "rows": rows_out,
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--db", default=DB)
    ap.add_argument("--platform-db", default=os.path.join(
        _ROOT, "data", "platform", "platform.db"))
    a = ap.parse_args(argv)
    out = {
        "schema_version": 1,
        "date": time.strftime("%Y-%m-%d"),
        "definitions": {
            "t0": "提问 → 首个可用结果（指标快路径命中 / SQL 首次跑出数）",
            "t1": "提问 → 可信结果（四道检查 + verify 全过，含 replan）",
        },
        "historical": historical(a.platform_db),
        "measured": measured(a.db, QUESTIONS),
    }
    text = json.dumps(out, ensure_ascii=False, indent=1)
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print("written:", a.out)
    print(text[:1200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
