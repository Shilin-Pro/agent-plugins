"""候选重调 e2e 验证：剪掉噪声表之后，最终 SQL 会不会变。

背景（这条教训必须记着）
------------------------
`eval_primary_ab` 曾用 Top1 涨 4.7pp 证明"仲裁有效"，e2e 一跑发现 6 题里 4 题
SQL 完全等价——因为 prompt_builder 把 6 张候选全塞给模型，模型自己就能挑。
所以候选质量指标（噪声数）涨了**不等于**答案变好，必须用真 LLM + 真库验证。

本脚本只跑"候选真的变了"的题：
  两侧都用同一套 prompt_builder，唯一差异是候选表集合
  A = 现仲裁（B 口径，只挪主表）
  C = 现仲裁 + 候选重调（剪维表/断链表）

判据：
  sql_equivalent  规范化后是否等价（等价 → 这次剪枝对答案无影响）
  非等价 → 两条都执行，把结果并排落盘，人工/后续脚本判对错

用法：
  E:/dify实战/excel2mysql/.venv/Scripts/python.exe -m plugins.nl2s.tests.eval_repick_e2e \
      --src results/runs/20261124-cq-final-k5.json --min-drop 2 \
      --json results/runs/20261124-repick-e2e.json
"""
import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.getcwd())

from plugins.nl2s import db as DB                     # noqa: E402
from plugins.nl2s import plugin as P                 # noqa: E402
from plugins.nl2s import prompt_builder as PB        # noqa: E402
from plugins.nl2s import repick as RP                # noqa: E402
from plugins.nl2s import selector as S               # noqa: E402
from plugins.nl2s.tests.eval_primary_e2e import normalize   # noqa: E402

_DEF_SRC = "results/runs/20261124-cq-final-k5.json"


def main(argv=None):
    ap = argparse.ArgumentParser(description="候选重调 e2e（A/B SQL 真对照）")
    ap.add_argument("--src", default=_DEF_SRC)
    ap.add_argument("--json", default="results/runs/20261124-repick-e2e.json")
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="data/catalog")
    ap.add_argument("--min-drop", type=int, default=2,
                    help="只跑噪声下降达到该幅度的题（默认 2：剪掉 ≥2 张才值得花调用）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true",
                    help="不调 LLM，只记录两侧 prompt 差异（额度不足时的确定性证据）")
    from .local_llm import add_local_args, patch_local, describe   # noqa: E402
    add_local_args(ap)
    args = ap.parse_args(argv)
    patch_local(args, P, "generate_sql")

    src = json.load(open(args.src, encoding="utf-8"))
    cases = [r for r in src["rows"]
             if r["b"]["noise"] - r["c"]["noise"] >= args.min_drop]
    if args.limit:
        cases = cases[:args.limit]
    if not cases:
        print("[跳过] 没有噪声下降达到 %d 的题" % args.min_drop)
        return 0

    idx = S.load_index(args.catalog_dir, args.db)
    glo = S.load_glossary(args.catalog_dir, args.db)
    rel = S.load_relations(args.catalog_dir, args.db)

    # 回放当时记录的仲裁结果（不重跑 LLM）：两侧用同一个主表，唯一变量是"剪没剪"
    arb = {}
    apath = "results/runs/20261124-ab-llm.json"
    if os.path.isfile(apath):
        for r in json.load(open(apath, encoding="utf-8")).get("rows") or []:
            if r.get("b_primary"):
                arb[r.get("q")] = r["b_primary"]

    rows = []
    t_all = time.time()
    for i, r in enumerate(cases, 1):
        q = r["q"]
        # 重算两侧，避免依赖旧 JSON 的中间态（口径改过一次）
        db_ = S.select_tables_detail(q, idx, glossary=glo, relations=rel,
                                     k=src.get("k", 5), max_tables=src.get("max_tables", 6),
                                     primary_override=arb.get(q))
        dc = RP.repick(q, db_, idx, rel, max_tables=src.get("max_tables", 6),
                       mode="dimall", abstain_no_hit=False)
        rec = {"q": q, "gt": r.get("gt"),
               "b_tables": db_["tables"], "c_tables": dc["tables"],
               "b_primary": db_["primary"], "c_primary": dc.get("primary"),
               "dropped": (dc.get("repick") or {}).get("dropped") or [],
               "gt_miss_b": r["b"]["gt_miss"], "gt_miss_c": r["c"]["gt_miss"]}
        for side, d in (("b", db_), ("c", dc)):
            prompt, meta = PB.build_prompt(
                q, [(t, "") for t in d["tables"]], catalog_dir=args.catalog_dir,
                db=args.db, glossary_hits=d.get("glossary") or [],
                join_hints=d.get("join_hints") or [])
            t0 = time.time()
            if args.dry_run:
                # 不调模型：只把"模型会看到什么"记下来。额度不足时这是唯一
                # 可得的确定性证据（prompt 少了哪些表、少了多少字符）。
                rec[side + "_sql"] = ""
                rec[side + "_error"] = "dry-run"
            else:
                try:
                    out = P.generate_sql(prompt)
                    rec[side + "_sql"] = out[0] if isinstance(out, (tuple, list)) else out
                    rec[side + "_error"] = ""
                except Exception as e:      # noqa: BLE001
                    # 单侧失败不能让整轮评测崩掉（实测：LLM 402 直接中断 26 题）
                    rec[side + "_sql"] = ""
                    rec[side + "_error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
            rec[side + "_chars"] = meta.get("prompt_chars")
            rec[side + "_tables_in_prompt"] = meta.get("tables_in_prompt")
            rec[side + "_ms"] = int((time.time() - t0) * 1000)
        both_ok = not rec["b_error"] and not rec["c_error"]
        rec["sql_equivalent"] = (normalize(rec["b_sql"]) == normalize(rec["c_sql"])
                                 if both_ok else None)
        rec["exec"] = None
        if both_ok and not rec["sql_equivalent"]:
            ex = {}
            for side in ("b", "c"):
                try:
                    rows_, cols_, err = DB.execute(rec[side + "_sql"], args.db, max_rows=10)
                    ex[side] = {"rows": rows_, "cols": cols_, "error": err}
                except Exception as e:   # noqa: BLE001
                    ex[side] = {"rows": None, "error": "%s: %s"
                                % (type(e).__name__, str(e)[:160])}
            rec["exec"] = ex
        rows.append(rec)
        tmpl = "等价" if rec["sql_equivalent"] else ("不同" if rec["sql_equivalent"] is False else "未测")
        print("[%d/%d] %-38s %s (tables %d→%d)" % (
            i, len(cases), q[:38], tmpl, len(db_["tables"]), len(dc["tables"])))

    n = len(rows)
    n_diff = sum(1 for r in rows if r["sql_equivalent"] is False)
    n_eq = sum(1 for r in rows if r["sql_equivalent"] is True)
    n_err = n - n_eq - n_diff
    summary = {"cases": n, "sql_equivalent": n_eq, "sql_different": n_diff,
               "not_measured": n_err, "dry_run": bool(args.dry_run),
               "llm": describe(args),
               "elapsed_s": int(time.time() - t_all),
               "avg_b_ms": int(sum(r["b_ms"] for r in rows) / n),
               "avg_c_ms": int(sum(r["c_ms"] for r in rows) / n),
               "avg_chars_b": int(sum(r["b_chars"] for r in rows) / n),
               "avg_chars_c": int(sum(r["c_chars"] for r in rows) / n),
               "avg_tables_b": round(sum(len(r["b_tables"]) for r in rows) / float(n), 2),
               "avg_tables_c": round(sum(len(r["c_tables"]) for r in rows) / float(n), 2)}
    print("\n=== 汇总 ===")
    print("题目 %d | SQL 等价 %d | 真正不同 %d | 未测 %d | 耗时 %ds" % (
        n, n_eq, n_diff, n_err, summary["elapsed_s"]))
    print("候选表平均 %.2f → %.2f 张；prompt 平均字符 %d → %d（省 %d%%）" % (
        summary["avg_tables_b"], summary["avg_tables_c"],
        summary["avg_chars_b"], summary["avg_chars_c"],
        100 * (summary["avg_chars_b"] - summary["avg_chars_c"])
        // max(1, summary["avg_chars_b"])))
    if n_err:
        from collections import Counter
        print("未测原因：%s" % dict(Counter(
            (r["b_error"] or r["c_error"]).split(":")[0] for r in rows if r["b_error"] or r["c_error"])))

    report = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "src": args.src, "db": args.db, "min_drop": args.min_drop,
              "summary": summary, "rows": rows}
    p = args.json if os.path.isabs(args.json) else os.path.join(os.getcwd(), args.json)
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("报告：%s" % args.json)

    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True).stdout.strip()
    except Exception:   # noqa: BLE001
        commit = ""
    led = "results/test_runs.jsonl"
    entry = {"ts": report["generated_at"], "suite": "repick_e2e", "commit": commit,
             "scope": "cases=%d min_drop=%d%s" % (n, args.min_drop,
                                                  " dry_run" if args.dry_run else ""),
             "result": "sql_equivalent=%d sql_different=%d not_measured=%d"
                       % (n_eq, n_diff, n_err),
             "json": args.json}
    with open(led, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
