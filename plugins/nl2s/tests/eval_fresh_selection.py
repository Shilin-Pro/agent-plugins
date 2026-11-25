# -*- coding: utf-8 -*-
"""选表层泛化对照：在**未参与调参**的 fresh 批次上，看规则改动是否还成立。

为什么单独一个脚本
------------------
`eval_candidate_quality` 用的是 85 题缓存集（query_pattern），那套题既是调参集
又是评测集；`eval_complex --batch fresh-*` 跑的是端到端（真 LLM，贵且掺杂
RAG 补表）。本脚本只测**选表层**：同一批 fresh 题，切一个开关，看候选集
GT 命中/噪声怎么变。零 LLM、秒级、可反复跑。

GT 来源：手写黄金 SQL 的 FROM/JOIN 表名（与 eval_selection_recall 同一套
抽取规则），不另写一份选表真值，避免两套真值漂移。

用法：
    python -m plugins.nl2s.tests.eval_fresh_selection
    python -m plugins.nl2s.tests.eval_fresh_selection --batch fresh-20261122
    python -m plugins.nl2s.tests.eval_fresh_selection --k 6 --json results/runs/x.json
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, os.path.dirname(ROOT))

from plugins.nl2s import selector as S                      # noqa: E402
from plugins.nl2s.tests import eval_complex as E            # noqa: E402

_TBL = re.compile(r"(?:FROM|JOIN)\s+(?:\w+\.)?(\d{2}_\w+)", re.I)

# 2026-11-24 待决策的行为词规则（还没进代码）：加进 _ORDER_FACT_WORDS 后，
# "买过/买了/购买过/下单" 会触发 _fact_targets 召回 04+05（只补候选、不改排序）。
BUY_VERBS = ("买过", "买了", "购买过", "下单")


def _quality(picked, gt):
    p, g = set(picked), set(gt or [])
    return {"hit": bool(g) and g <= p,
            "miss": sorted(g - p),
            "noise": len(p - g)}


def _run(cases, index, glossary, relations, k, max_tables):
    out = []
    for cid, q, sql, _cmp, tag, _note in cases:
        gt = sorted(set(_TBL.findall(sql)))
        d = S.select_tables_detail(q, index, glossary=glossary, relations=relations,
                                   k=k, max_tables=max_tables)
        out.append({"id": cid, "q": q, "tag": tag, "gt": gt,
                    "picked": list(d.get("tables") or []),
                    "primary": d.get("primary"),
                    "q_": _quality(d.get("tables") or [], gt)})
    return out


def _summary(rows):
    n = len(rows)
    return {"n": n,
            "hit": sum(1 for r in rows if r["q_"]["hit"]),
            "noise": sum(r["q_"]["noise"] for r in rows),
            "miss_q": sum(1 for r in rows if r["q_"]["miss"])}


def main(argv=None):
    ap = argparse.ArgumentParser(description="fresh 批次选表层泛化对照")
    ap.add_argument("--db", default=E.DB)
    ap.add_argument("--catalog-dir", default="")
    ap.add_argument("--batch", default=E.BATCH_FRESH_1124)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--max-tables", type=int, default=6)
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    cases = dict(E.BATCHES).get(args.batch)
    if not cases:
        print("没有这个批次：%s（可选 %s）" % (args.batch, [b[0] for b in E.BATCHES]))
        return 2
    catalog_dir = args.catalog_dir or os.path.join(ROOT, "data", "catalog")
    index = S.load_index(catalog_dir, args.db)
    if not index:
        print("[跳过] catalog 里没有库 %s" % args.db)
        return 0
    glossary = S.load_glossary(catalog_dir, args.db)
    relations = S.load_relations(catalog_dir, args.db)

    base_rows = _run(cases, index, glossary, relations, args.k, args.max_tables)

    saved = S._ORDER_FACT_WORDS
    S._ORDER_FACT_WORDS = saved + BUY_VERBS
    try:
        verb_rows = _run(cases, index, glossary, relations, args.k, args.max_tables)
    finally:
        S._ORDER_FACT_WORDS = saved

    by_id = {r["id"]: r for r in verb_rows}
    print("=== %s：选表层泛化对照（k=%d / max_tables=%d，%d 题）===" % (
        args.batch, args.k, args.max_tables, len(cases)))
    print("%-6s %-6s %-6s %-6s %s" % ("ID", "基线", "加规则", "噪声", "问题"))
    for r in base_rows:
        v = by_id[r["id"]]
        print("%-6s %-6s %-6s %-6s %s" % (
            r["id"],
            "✓" if r["q_"]["hit"] else "✗",
            "✓" if v["q_"]["hit"] else "✗",
            "%d→%d" % (r["q_"]["noise"], v["q_"]["noise"]),
            r["q"][:44]))
        if not r["q_"]["hit"]:
            print("       └ 基线缺 %s" % ",".join(r["q_"]["miss"]))

    sa, sv = _summary(base_rows), _summary(verb_rows)
    print("\n汇总：基线 GT %d/%d（噪声 %d）→ 加交易动词 %d/%d（噪声 %d）" % (
        sa["hit"], sa["n"], sa["noise"], sv["hit"], sv["n"], sv["noise"]))
    regress = [r for r in base_rows if r["q_"]["hit"] and not by_id[r["id"]]["q_"]["hit"]]
    print("回退 %d 题；噪声上升 %d 题" % (
        len(regress),
        sum(1 for r in base_rows if by_id[r["id"]]["q_"]["noise"] > r["q_"]["noise"])))

    if args.json:
        p = args.json if os.path.isabs(args.json) else os.path.join(ROOT, args.json)
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump({"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "batch": args.batch, "k": args.k,
                       "max_tables": args.max_tables,
                       "buy_verbs": list(BUY_VERBS),
                       "baseline": {"summary": sa, "rows": base_rows},
                       "with_buy_verbs": {"summary": sv, "rows": verb_rows}},
                      f, ensure_ascii=False, indent=2)
        print("报告：%s" % args.json)
        try:
            commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                    capture_output=True, text=True).stdout.strip()
        except Exception:  # noqa: BLE001
            commit = ""
        entry = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "suite": "fresh_selection", "commit": commit,
                 "scope": "batch=%s k=%d n=%d 基线 vs +交易动词(原型)" % (
                     args.batch, args.k, sa["n"]),
                 "result": "GT %d/%d → %d/%d，噪声 %d→%d，回退 %d" % (
                     sa["hit"], sa["n"], sv["hit"], sv["n"],
                     sa["noise"], sv["noise"], len(regress)),
                 "json": args.json}
        led = os.path.join(ROOT, "results", "test_runs.jsonl")
        with open(led, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
