# -*- coding: utf-8 -*-
"""候选集质量评测：不看主表排第几，只看"给模型的这筐表"值不值。

为什么要另立一套指标
--------------------
`eval_selection_recall` 的 Top1/Top3/全覆盖只看**主表位置**和**答案表在不在**。
实测（`results/runs/20261124-ab-e2e.json`）证明：6 张候选全被塞进 prompt 后，
主表排第几对最终 SQL 几乎没有影响——Top1 涨了 4.7pp，SQL 却 4/6 完全等价。
所以真正该盯的是候选集本身：

  gt_hit   答案表是否给全（gt ⊆ picked）
  noise    多给了几张无关表（|picked - gt|）——给太多会诱导模型挑错、编 JOIN
  broken   候选里有几张与主表 JOIN 不上（模型只能自己编联表条件 → 静默错误）
  avg_hop  候选到主表的平均跳数（衡量"这筐表是不是围着主表组织的"）

三种策略对比
------------
  A 基线   select_tables_detail(k, max_tables)          现状
  B 现仲裁 A + primary_override（--arbiter-json 回放）   只挪主表位置
  C 重调   B + repick.repick()                          按"问题需要哪些列"摘除+回填

跑法
----
  python -m plugins.nl2s.tests.eval_candidate_quality
  python -m plugins.nl2s.tests.eval_candidate_quality --k 6 --max-tables 6
  python -m plugins.nl2s.tests.eval_candidate_quality --mode rank --json <path>
"""
import argparse
import json
import os
import subprocess
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, os.path.dirname(ROOT))

from plugins.nl2s import repick as RP                 # noqa: E402
from plugins.nl2s import selector as S                # noqa: E402
from plugins.nl2s.tests import eval_selection_recall as EC   # noqa: E402


def hop_map(primary, relations):
    adj = RP._adj(relations)
    hops = {primary: 0}
    frontier = [primary]
    while frontier:
        nxt = []
        for cur in frontier:
            for nb in adj.get(cur, ()):
                if nb not in hops:
                    hops[nb] = hops[cur] + 1
                    nxt.append(nb)
        frontier = nxt
    return hops


def quality(picked, gt, hops):
    p, g = set(picked), set(gt or [])
    hs = [hops.get(n, 99) for n in picked]
    return {
        "hit": bool(g) and g <= p,
        "gt_miss": sorted(g - p),
        "noise": len(p - g),
        "noise_tables": sorted(p - g),
        "avg_hop": round(sum(hs) / len(hs), 2) if hs else 0.0,
        "broken": sum(1 for h in hs if h >= 99),
    }


def summarise(rows, key):
    n = len(rows)
    if not n:
        return {}
    return {
        "n": n,
        "hit": sum(1 for r in rows if r[key]["hit"]),
        "noise_total": sum(r[key]["noise"] for r in rows),
        "noise_avg": round(sum(r[key]["noise"] for r in rows) / n, 2),
        "avg_hop": round(sum(r[key]["avg_hop"] for r in rows) / n, 2),
        "broken_q": sum(1 for r in rows if r[key]["broken"] > 0),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="候选集质量评测（GT 命中/噪声/断链）")
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="")
    ap.add_argument("--k", type=int, default=5, help="BM25 top-k，默认同生产 SEL_K=5")
    ap.add_argument("--max-tables", type=int, default=6,
                    help="候选上限，默认同生产 SEL_MAX_TABLES=6")
    ap.add_argument("--mode", default="dim", choices=("prune", "structural", "dim", "dim1", "dimall"),
                    help="剪枝范围：prune=所有零命中表 / structural=只剪结构性补表 / "
                         "dim=只剪维表 / dim1|dimall=维表+实体疑问句保护")
    ap.add_argument("--refill", action="store_true", help="剪出的空位是否回填（默认不回填）")
    ap.add_argument("--no-abstain", action="store_true",
                    help="收窄放弃条件：只有主表零命中才放弃（默认：任一辅助表零命中就放弃）")
    ap.add_argument("--arbiter-json", default="results/runs/20261124-ab-llm.json",
                    help="回放仲裁结果的 JSON（取每题的 b_primary 作为 B/C 主表）")
    ap.add_argument("--json", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--show-all", action="store_true", help="打印全部题目，不只打印有变化的")
    args = ap.parse_args(argv)

    pdb = EC.platform_db()
    if not pdb:
        print("[跳过] 找不到平台缓存库（data/platform/platform.db）")
        return 0
    cases = EC.load_cases(pdb)
    if args.limit:
        cases = cases[:args.limit]
    if not cases:
        print("[跳过] query_pattern 里没有可用样本")
        return 0

    catalog_dir = args.catalog_dir or os.path.join(ROOT, "data", "catalog")
    index = S.load_index(catalog_dir, args.db)
    if not index:
        print("[跳过] catalog 里没有库 %s 的表索引" % args.db)
        return 0
    glossary = S.load_glossary(catalog_dir, args.db)
    relations = S.load_relations(catalog_dir, args.db)

    # 回放已记录的仲裁结果（不重复烧 LLM）：没有记录的题 B/C 沿用基线主表
    arb = {}
    apath = args.arbiter_json if os.path.isabs(args.arbiter_json) else os.path.join(ROOT, args.arbiter_json)
    if os.path.isfile(apath):
        try:
            with open(apath, encoding="utf-8") as f:
                for r in json.load(f).get("rows") or []:
                    if r.get("b_primary"):
                        arb[r.get("q")] = r["b_primary"]
        except (OSError, ValueError):
            arb = {}

    rows = []
    for q, gt in cases:
        da = S.select_tables_detail(q, index, glossary=glossary, relations=relations,
                                    k=args.k, max_tables=args.max_tables)
        ov = arb.get(q)
        db_ = S.select_tables_detail(q, index, glossary=glossary, relations=relations,
                                     k=args.k, max_tables=args.max_tables,
                                     primary_override=ov)
        dc = RP.repick(q, db_, index, relations, max_tables=args.max_tables,
                       mode=args.mode, refill=args.refill,
                       abstain_no_hit=not args.no_abstain)
        prim = dc.get("primary") or db_.get("primary")
        hops = hop_map(prim, relations)
        rec = {
            "q": q, "gt": sorted(gt), "primary": prim,
            "a_tables": list(da.get("tables") or []),
            "b_tables": list(db_.get("tables") or []),
            "c_tables": list(dc.get("tables") or []),
            "a": quality(da.get("tables") or [], gt, hops),
            "b": quality(db_.get("tables") or [], gt, hops),
            "c": quality(dc.get("tables") or [], gt, hops),
            "repick": dc.get("repick"),
            "sources": {"fk_added": list(da.get("fk_added") or []),
                        "fact_recalled": list(da.get("fact_recalled") or []),
                        "supplement": list(da.get("supplement_added") or [])},
        }
        rows.append(rec)
        changed = rec["a"]["noise"] != rec["c"]["noise"] or rec["a"]["hit"] != rec["c"]["hit"]
        if args.show_all or changed:
            print("%-40s A %s/%d  C %s/%d  drop=%s refill=%s" % (
                q[:40],
                "✓" if rec["a"]["hit"] else "✗", rec["a"]["noise"],
                "✓" if rec["c"]["hit"] else "✗", rec["c"]["noise"],
                ",".join((rec["repick"] or {}).get("dropped") or []) or "-",
                ",".join((rec["repick"] or {}).get("refilled") or []) or "-"))

    sa, sb, sc = (summarise(rows, k) for k in ("a", "b", "c"))
    print("\n=== 汇总（%d 题，k=%d / max_tables=%d / mode=%s）===" % (
        len(rows), args.k, args.max_tables, args.mode))
    print("%-8s %-12s %-14s %-10s %s" % ("策略", "GT 命中", "噪声(总/均)", "断链题", "平均跳数"))
    for name, s in (("A 基线", sa), ("B 现仲裁", sb), ("C 重调", sc)):
        print("%-8s %-12s %-14s %-10d %.2f" % (
            name, "%d/%d" % (s["hit"], s["n"]),
            "%d / %.2f" % (s["noise_total"], s["noise_avg"]),
            s["broken_q"], s["avg_hop"]))

    regress = [r for r in rows if r["b"]["hit"] and not r["c"]["hit"]]
    gain = [r for r in rows if r["c"]["noise"] < r["b"]["noise"]]
    worse = [r for r in rows if r["c"]["noise"] > r["b"]["noise"]]
    abstain = [r for r in rows if (r["repick"] or {}).get("abstain")]
    print("\n噪声下降 %d 题 / 上升 %d 题 / GT 丢失 %d 题 / 放弃重调 %d 题" % (
        len(gain), len(worse), len(regress), len(abstain)))
    for r in regress[:8]:
        print("  [GT 丢失] %s → 缺 %s" % (r["q"][:38], ",".join(r["c"]["gt_miss"])))
    for r in worse[:8]:
        print("  [噪声上升] %s → +%s" % (
            r["q"][:38], ",".join(sorted(set(r["c"]["noise_tables"]) - set(r["b"]["noise_tables"])))))
    if abstain:
        from collections import Counter
        print("  放弃原因：%s" % dict(Counter(
            (r["repick"] or {}).get("abstain") for r in abstain)))

    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "db": args.db, "k": args.k, "max_tables": args.max_tables, "mode": args.mode,
        "arbiter_json": os.path.relpath(apath, ROOT) if os.path.isfile(apath) else "",
        "summary": {"a": sa, "b": sb, "c": sc,
                    "noise_down": len(gain), "noise_up": len(worse),
                    "gt_lost": len(regress), "abstain": len(abstain)},
        "rows": rows,
    }
    if args.json:
        p = args.json if os.path.isabs(args.json) else os.path.join(ROOT, args.json)
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print("\n报告：%s" % args.json)
        try:
            commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                    capture_output=True, text=True).stdout.strip()
        except Exception:  # noqa: BLE001
            commit = ""
        led = os.path.join(ROOT, "results", "test_runs.jsonl")
        entry = {"ts": report["generated_at"], "suite": "candidate_quality",
                 "commit": commit,
                 "scope": "n=%d k=%d max=%d mode=%s" % (len(rows), args.k, args.max_tables, args.mode),
                 "result": "A %d/%d noise %.2f → C %d/%d noise %.2f" % (
                     sa["hit"], sa["n"], sa["noise_avg"],
                     sc["hit"], sc["n"], sc["noise_avg"]),
                 "json": args.json}
        os.makedirs(os.path.dirname(led) or ".", exist_ok=True)
        with open(led, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
