# -*- coding: utf-8 -*-
"""原型：把仲裁候选从"裁剪后"改成"BM25 未裁剪 Top-k"，能否救回缺表题。

背景（用户 2026-11-24 16:59 指出的顺序错误）
------------------------------------------
当前 plugin.py:302-310：
    detail = run_select(...)   # 已跑完 _keep_connected，候选被裁过两轮
    arbiter.arbitrate(..., detail)   # 从裁剪后的 2 张里挑主表 → 挑不到被裁掉的答案表
正确顺序（用户说的）：
    BM25 Top-k（未裁剪）→ 选主表（规则/LLM）→ 裁剪

典型题「本月联想小新电脑买了多少台」k=5：
    BM25 Top6 = 03(101.91), 01(8.56), 04(4.21), 10(3.77), 08(2.99), 05(2.89)
    k=5 截断 → 05 出局 → 主表 03 是维表、邻居只有 01/05/09
    → _keep_connected 把 04/10/08 剪光 → 最终只剩 03+01 两张
    → arbiter 从这两张挑，永远挑不到 04_fact_order

本原型对比两种候选池：
    A 现状：detail["tables"]（裁剪后，2 张）
    B 改后：BM25 scores Top-6（未裁剪，6 张）
用本地 qwen3.5 或 mock 跑仲裁，看 primary 与重选后 GT 命中。

用法：
  E:/dify实战/excel2mysql/.venv/Scripts/python.exe -m plugins.nl2s.tests.eval_precut_arbiter --local
  python -m plugins.nl2s.tests.eval_precut_arbiter --mock   # 不调模型，只看两池差异
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())

from plugins.nl2s import primary_arbiter as PA                # noqa: E402
from plugins.nl2s import selector as S                        # noqa: E402
from plugins.nl2s.tests.eval_k_sweep_e2e import local_generate_sql  # noqa: E402

DEF_Q = "本月联想小新电脑买了多少台"


def local_call(msgs, model="qwen3.5:4b-4k", base="http://127.0.0.1:11434"):
    user = next((m["content"] for m in msgs if m["role"] == "user"), "")
    return local_generate_sql(user, model, base)


def main(argv=None):
    ap = argparse.ArgumentParser(description="仲裁候选池：裁剪后 vs BM25未裁剪")
    ap.add_argument("--q", default=DEF_Q)
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="data/catalog")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--mock", action="store_true", help="只打印两池，不调模型")
    ap.add_argument("--json", default="results/runs/20261124-precut-arbiter.json")
    args = ap.parse_args(argv)

    cat, db = args.catalog_dir, args.db
    idx = S.load_index(cat, db); glo = S.load_glossary(cat, db); rel = S.load_relations(cat, db)
    detail = S.select_tables_detail(args.q, idx, glossary=glo, relations=rel,
                                    k=args.k, max_tables=6)
    ranked = sorted(detail["scores"].items(), key=lambda kv: -kv[1])
    post_cut = list(detail["tables"])
    precut6 = [n for n, s in ranked if s > 0][:6]

    print("问题:", args.q)
    print("主表(规则):", detail["primary"], "| 门控:", PA.needs_arbitration(detail, args.q))
    print("\nA 现状池（裁剪后 %d 张）:%s" % (len(post_cut), post_cut))
    print("B 改后池（BM25未裁剪 Top6 %d 张）:%s" % (len(precut6), precut6))
    gt = {"03_dim_product", "04_fact_order", "05_fact_order_item"}
    print("\nGT:", sorted(gt))
    print("A 池含 GT 主表 04_fact_order?", "04_fact_order" in post_cut)
    print("B 池含 GT 主表 04_fact_order?", "04_fact_order" in precut6)

    rows = []
    for label, pool in (("post_cut", post_cut), ("precut6", precut6)):
        fake_detail = dict(detail, tables=pool)
        msgs = PA.build_messages(args.q, idx, fake_detail, max_candidates=len(pool))
        rec = {"pool": label, "tables": pool}
        if args.mock:
            rec["primary"] = "(mock)"
        else:
            t0 = time.time()
            try:
                if args.local:
                    reply = local_call(msgs)
                else:
                    reply = PA.dbmod.call_llm(msgs)
                rec["reply"] = str(reply)[:200]
                rec["primary"] = PA.parse_reply(reply, pool)
            except Exception as e:       # noqa: BLE001
                rec["primary"] = None
                rec["error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
            rec["ms"] = int((time.time() - t0) * 1000)
        # 用判出的主表重选，看 GT 是否齐
        if rec.get("primary"):
            d2 = S.select_tables_detail(args.q, idx, glossary=glo, relations=rel,
                                        k=args.k, max_tables=6,
                                        primary_override=rec["primary"])
            rec["repicked"] = d2["tables"]
            rec["gt_hit"] = gt <= set(d2["tables"])
            rec["gt_miss"] = sorted(gt - set(d2["tables"]))
        else:
            rec["repicked"] = post_cut
            rec["gt_hit"] = gt <= set(post_cut)
            rec["gt_miss"] = sorted(gt - set(post_cut))
        rows.append(rec)
        print("\n[%s] primary=%s | 重选=%s | GT命中=%s 缺=%s" % (
            label, rec.get("primary"), rec["repicked"], rec["gt_hit"], rec["gt_miss"]))

    report = {"q": args.q, "gt": sorted(gt), "k": args.k,
              "gate": PA.needs_arbitration(detail, args.q),
              "post_cut": post_cut, "precut6": precut6, "rows": rows}
    p = args.json if os.path.isabs(args.json) else os.path.join(os.getcwd(), args.json)
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("\n数据:", args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
