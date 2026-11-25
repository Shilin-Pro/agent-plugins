# -*- coding: utf-8 -*-
"""RAG 补表通道增益对照：开 vs 关（历史评估脚本）。

状态（2026-11-24）：这条通道已从**生产链路移除**（plugin.py 不再传 supplement），
结论是开/关 GT 完全等价、开着只多 2 张噪声、每题白花 3ms。
本脚本保留用于两件事：① 复现那份结论；② 未来表数上百、要重新评估兜底时直接跑。

背景
----
`plugin.py` 阶段 a0（v1.2.0 之后）曾在选表**之前**做一次关键词召回：

    SchemaStore.search_text(db, question, k=5, kinds=("table",), embed=False)
      → supplement 表名列表
      → selector.select_tables_detail(..., supplement=supplement)

注释写的意图是「只补候选、不参与排序」。但没人量过它到底补了什么：
补进来的是 GT 需要的表，还是纯噪声？会不会挤掉本该入选的表？

本脚本回答三个问题
------------------
1. 有效补表率：supplement 里有多少张**真的进了最终候选**（且原本不在）；
2. GT 增益：开/关两种情况下 `gt ⊆ picked` 的题数差；
3. 噪声与断链成本：多给了几张表、有几张与主表 JOIN 不上。

题集
----
- 85 题真实问法（`query_pattern`，与 eval_candidate_quality 同源）
- fresh-20261124 / fresh-20261122（未参与调参，GT 取自手写黄金 SQL 的 FROM/JOIN）

用法
----
    python -m plugins.nl2s.tests.eval_supplement_ab
    python -m plugins.nl2s.tests.eval_supplement_ab --k 5 --max-tables 6
    python -m plugins.nl2s.tests.eval_supplement_ab --json results/runs/x.json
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

from plugins.nl2s import selector as S                        # noqa: E402
from plugins.nl2s.tests import eval_complex as E             # noqa: E402
from plugins.nl2s.tests import eval_selection_recall as ER    # noqa: E402
from plugins.nl2s.tests.eval_candidate_quality import hop_map, quality  # noqa: E402

_TBL = re.compile(r"(?:FROM|JOIN)\s+(?:\w+\.)?(\d{2}_\w+)", re.I)


def _supplement(store, db, question, k=5):
    rows = store.search_text(db, question, k=k, kinds=("table",), embed=False)
    return [str(r["table_name"]) for r in rows if r.get("table_name")]


def _pick(index, glossary, relations, q, k, max_tables, supp):
    return S.select_tables_detail(q, index, glossary=glossary, relations=relations,
                                  k=k, max_tables=max_tables, supplement=supp)


def _one(index, glossary, relations, store, db, q, gt, k, max_tables, supp_k=5):
    t0 = time.time()
    supp = _supplement(store, db, q, supp_k)
    t_supp = (time.time() - t0) * 1000

    off = _pick(index, glossary, relations, q, k, max_tables, None)
    on = _pick(index, glossary, relations, q, k, max_tables, supp)

    p_off, p_on = list(off.get("tables") or []), list(on.get("tables") or [])
    # 有效补表 = supplement 里既不在原候选、又真的进了新候选
    effective = [t for t in supp if t not in p_off and t in p_on]
    added = [t for t in p_on if t not in p_off]
    dropped = [t for t in p_off if t not in p_on]

    hops_off = hop_map(off.get("primary"), relations) if off.get("primary") else {}
    hops_on = hop_map(on.get("primary"), relations) if on.get("primary") else {}
    return {
        "q": q,
        "gt": sorted(gt or []),
        "supp": supp,
        "effective": effective,
        "added": added,
        "dropped": dropped,
        "primary_off": off.get("primary"),
        "primary_on": on.get("primary"),
        "tables_off": p_off,
        "tables_on": p_on,
        "off": quality(p_off, gt, hops_off),
        "on": quality(p_on, gt, hops_on),
        "supp_ms": round(t_supp, 1),
        "supp_in_gt": [t for t in supp if t in (gt or [])],
    }


def _summarise(rows, key):
    n = len(rows)
    if not n:
        return {}
    return {
        "n": n,
        "hit": sum(1 for r in rows if r[key]["hit"]),
        "noise_total": sum(r[key]["noise"] for r in rows),
        "noise_avg": round(sum(r[key]["noise"] for r in rows) / n, 2),
        "broken_q": sum(1 for r in rows if r[key]["broken"] > 0),
    }


def _load_cases(which, catalog_dir, db):
    """→ [(id, question, gt_set)]"""
    out = []
    if which == "platform":
        pdb = ER.platform_db()
        if not pdb:
            print("[跳过] 找不到平台缓存库 data/platform/platform.db")
            return []
        for q, gt in ER.load_cases(pdb):
            out.append(("-", q, set(gt or [])))
        return out
    cases = dict(E.BATCHES).get(which)
    if not cases:
        print("[跳过] 未知批次 %s" % which)
        return []
    for cid, q, sql, _cmp, _tag, _note in cases:
        out.append((cid, q, set(_TBL.findall(sql))))
    return out


def _run(label, cases, index, glossary, relations, store, db, k, max_tables,
         supp_k=5):
    rows = [_one(index, glossary, relations, store, db, q, gt, k, max_tables, supp_k)
            for _cid, q, gt in cases]
    a, b = _summarise(rows, "off"), _summarise(rows, "on")
    eff = sum(len(r["effective"]) for r in rows)
    supp_total = sum(len(r["supp"]) for r in rows)
    print("=== %s（%d 题，k=%d，max=%d） ===" % (label, len(rows), k, max_tables))
    print("  GT 全覆盖   关 %d/%d → 开 %d/%d  (%+d)"
          % (a["hit"], a["n"], b["hit"], b["n"], b["hit"] - a["hit"]))
    print("  噪声总数   关 %d (均 %.2f) → 开 %d (均 %.2f)  (%+d)"
          % (a["noise_total"], a["noise_avg"], b["noise_total"], b["noise_avg"],
             b["noise_total"] - a["noise_total"]))
    print("  断链题数   关 %d → 开 %d" % (a["broken_q"], b["broken_q"]))
    print("  补表召回   %d 张，其中有效入候选 %d 张（%.0f%%），命中 GT %d 张"
          % (supp_total, eff, (100.0 * eff / supp_total) if supp_total else 0,
             sum(len(r["supp_in_gt"]) for r in rows)))
    print("  平均耗时   补表检索 %.1fms/题"
          % (sum(r["supp_ms"] for r in rows) / len(rows)))
    changed = [r for r in rows if r["tables_off"] != r["tables_on"]]
    print("  候选有变化 %d 题" % len(changed))
    for r in changed:
        print("   · %s" % r["q"][:34])
        print("       加 %s 减 %s  GT命中 %s→%s"
              % (r["added"] or "[]", r["dropped"] or "[]",
                 r["off"]["hit"], r["on"]["hit"]))
    print()
    return {"label": label, "k": k, "max_tables": max_tables,
            "off": a, "on": b, "rows": rows,
            "effective": eff, "supp_total": supp_total,
            "supp_ms_avg": round(sum(r["supp_ms"] for r in rows) / len(rows), 1)}


def main(argv=None):
    ap = argparse.ArgumentParser(description="RAG 补表通道开/关对照")
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--max-tables", type=int, default=6)
    ap.add_argument("--supp-k", type=int, default=5, help="补表召回条数，默认同生产 k=5")
    ap.add_argument("--sets", default="platform,fresh-20261124,fresh-20261122",
                    help="逗号分隔：platform / fresh-YYYYMMDD / all")
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    catalog_dir = args.catalog_dir or os.path.join(ROOT, "data", "catalog")
    index = S.load_index(catalog_dir, args.db)
    if not index:
        print("[跳过] catalog 里没有库 %s 的表索引" % args.db)
        return 0
    glossary = S.load_glossary(catalog_dir, args.db)
    relations = S.load_relations(catalog_dir, args.db)

    try:
        from pluginlib.schema_store import SchemaStore
    except Exception as e:  # noqa: BLE001
        print("[跳过] 无法加载 SchemaStore：%s" % e)
        return 0
    store = SchemaStore()

    sets = [s.strip() for s in args.sets.split(",") if s.strip()]
    if "all" in sets:
        sets = ["platform"] + [n for n, _ in E.BATCHES if n.startswith("fresh-")]

    results = []
    try:
        for which in sets:
            cases = _load_cases(which, catalog_dir, args.db)
            if not cases:
                continue
            label = "85 题真实问法" if which == "platform" else which
            results.append(_run(label, cases, index, glossary, relations, store,
                                args.db, args.k, args.max_tables, args.supp_k))
    finally:
        store.close()

    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"argv": sys.argv[1:], "sets": results}, f,
                      ensure_ascii=False, indent=2)
        print("JSON → %s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
