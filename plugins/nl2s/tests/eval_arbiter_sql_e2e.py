# -*- coding: utf-8 -*-
"""仲裁改动 SQL 层 e2e 复核：主表翻对了，SQL 是否真的答对？

为什么需要（2026-11-24 审查）
----------------------------
eval_primary_ab 只量"选表层"指标（Top1/GT 覆盖），实测本次仲裁改动
B Top1 76→76 零增益——但关键题（「本月联想小新电脑买了多少台」）主表
从维表 03_dim_product 翻到事实表 04_fact_order。SQL 层是否真有收益
（prompt 里终于有 quantity/order_time），必须生成 SQL 并执行才知道。

对照两侧（同一题、同一 prompt 预算、同一模型）：
  A 基线   detail = select_tables_detail(question)          主表=维表
  B 仲裁后 detail = select_tables_detail(..., primary_override=仲裁结果)
两侧 prompt 都按 max_chars 构建；记录裁表（防预算污染，见 k-sweep 教训）。

跑法
----
  python -m plugins.nl2s.tests.eval_arbiter_sql_e2e --local
  python -m plugins.nl2s.tests.eval_arbiter_sql_e2e --local --questions '问1|问2'
"""
import argparse
import json
import os
import sys
import time
from urllib import request

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, ROOT)

from plugins.nl2s import db as DB               # noqa: E402
from plugins.nl2s import plugin as P             # noqa: E402
from plugins.nl2s import prompt_builder as PB    # noqa: E402
from plugins.nl2s import primary_arbiter as A     # noqa: E402
from plugins.nl2s import selector as S            # noqa: E402
from plugins.nl2s.tests.eval_k_sweep_e2e import local_generate_sql, normalize  # noqa: E402

DEFAULT_QS = (
    "本月联想小新电脑买了多少台",
    "联想小新电脑上个月赚到了多少钱",
)


def main(argv=None):
    ap = argparse.ArgumentParser(description="仲裁改动 SQL 层 e2e 对照")
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="data/catalog")
    ap.add_argument("--k", type=int, default=6, help="同 eval_primary_ab 的 k=6")
    ap.add_argument("--max-tables", type=int, default=6)
    ap.add_argument("--budget", type=int, default=4500,
                    help="本地 4B 用 4500（3500 会裁掉 04_fact_order 污染对照）")
    ap.add_argument("--local", action="store_true", help="走本地 Ollama")
    ap.add_argument("--local-model", default="qwen3.5:4b-4k")
    ap.add_argument("--local-base", default="http://127.0.0.1:11434")
    ap.add_argument("--questions", default="", help="自定义题，用 | 分隔")
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    if args.local:
        # --local 必须同时接管仲裁调用，否则 arbitrate 走云端（402）→
        # primary=None → B 侧空白，对照直接失效（2026-11-24 踩过）。
        def _local_llm(messages, timeout=None, **kw):
            payload = {"model": args.local_model, "stream": False,
                       "think": False, "messages": list(messages or []),
                       "options": {"temperature": 0, "num_predict": 160}}
            req = request.Request(
                args.local_base.rstrip("/") + "/api/chat",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with request.urlopen(req, timeout=int(timeout or 120)) as r:
                out = json.loads(r.read().decode())
            return (out.get("message") or {}).get("content") or ""
        A.dbmod.call_llm = _local_llm
        print("[本地模型] %s（仲裁与 SQL 生成均走本地）" % args.local_model)

    qs = [q for q in args.questions.split("|") if q] or list(DEFAULT_QS)
    idx = S.load_index(args.catalog_dir, args.db)
    glo = S.load_glossary(args.catalog_dir, args.db)
    rel = S.load_relations(args.catalog_dir, args.db)
    rows = []
    t_all = time.time()
    for q in qs:
        d_a = S.select_tables_detail(q, idx, glossary=glo, relations=rel,
                                     k=args.k, max_tables=args.max_tables)
        info = A.arbitrate(q, args.db, args.catalog_dir, idx, d_a)
        primary = info.get("primary")
        d_b = S.select_tables_detail(q, idx, glossary=glo, relations=rel,
                                     k=args.k, max_tables=args.max_tables,
                                     primary_override=primary) if primary else None
        row = {"q": q, "gate": info.get("gate"), "arb_primary": primary,
               "a_primary": d_a.get("primary"),
               "b_primary": d_b.get("primary") if d_b else None,
               "a_tables": d_a["tables"],
               "b_tables": d_b["tables"] if d_b else None}
        for side, detail in (("a", d_a), ("b", d_b)):
            if not detail:
                row[side + "_sql"] = ""
                row[side + "_error"] = "仲裁未判出"
                continue
            prompt, meta = PB.build_prompt(
                q, [(t, "") for t in detail["tables"]],
                catalog_dir=args.catalog_dir, db=args.db, max_chars=args.budget)
            try:
                if args.local:
                    sql = local_generate_sql(prompt, args.local_model,
                                             args.local_base)
                else:
                    gen = P.generate_sql(prompt)
                    sql = gen[0] if isinstance(gen, (tuple, list)) else gen
                row[side + "_sql"] = sql
                row[side + "_error"] = ""
            except Exception as e:  # noqa: BLE001
                row[side + "_sql"] = ""
                row[side + "_error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
            row[side + "_prompt_chars"] = meta.get("prompt_chars")
            row[side + "_tables_dropped"] = meta.get("tables_dropped") or []
        both = not row.get("a_error") and not row.get("b_error")
        row["sql_equivalent"] = (normalize(row["a_sql"]) == normalize(row["b_sql"])) if both else None
        if both and not row["sql_equivalent"]:
            ex = {}
            for side in ("a", "b"):
                try:
                    rs, cols, err = DB.execute(row[side + "_sql"], args.db, max_rows=10)
                    ex[side] = {"rows": rs, "cols": cols, "error": err}
                except Exception as e:  # noqa: BLE001
                    ex[side] = {"rows": None,
                                "error": "%s: %s" % (type(e).__name__, str(e)[:160])}
            row["exec"] = ex
        rows.append(row)
        print("[%d/%d] %s | gate=%s %s→%s | SQL %s" % (
            len(rows), len(qs), q[:26], row["gate"], row["a_primary"],
            row["b_primary"], "等价" if row["sql_equivalent"] else "不同"))
        for side in ("a", "b"):
            e = row.get("exec", {}).get(side) if row.get("exec") else None
            print("   [%s] %s" % (side.upper(),
                                  json.dumps(e, ensure_ascii=False)[:220] if e else row[side + "_sql"][:150]))

    summary = {"n": len(rows), "sql_different": sum(r["sql_equivalent"] is False for r in rows),
               "sql_equivalent": sum(r["sql_equivalent"] is True for r in rows),
               "llm": ("local:%s" % args.local_model) if args.local else "cloud",
               "budget": args.budget, "k": args.k,
               "elapsed_s": int(time.time() - t_all),
               "note": "本地 4B 方向性证据，不等同云端结果"}
    report = {"summary": summary, "rows": rows}
    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print("\n报告：", args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
