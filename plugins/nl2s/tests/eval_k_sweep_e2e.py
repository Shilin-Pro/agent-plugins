# -*- coding: utf-8 -*-
"""k=5 vs k=6 的 e2e 差分评测：只跑候选真的不同的题。

为什么不全跑
------------
85 题里按候选差异分三层（实测）：
  40 题  k5/k6 候选**完全相同**          → prompt 逐字相同，SQL 必然相同，不用烧 token
  44 题  仅成员微调（答案表两侧都在）    → 模型看全 schema 后多半自选对表，低信息量
  1  题  **答案表进出**（命中翻转）      → k5 无原料、k6 有原料，这才是要验证的

本脚本默认只跑"答案表进出"层（`--layer flip`），可选跑全部差异题
（`--layer all-diff`）。候选从 k5/k6 的 candidate_quality JSON 回放，
不重跑选表逻辑——保证 e2e 比的就是那两份候选本身。

判定
----
两侧都成功才计入：
  sql_equivalent=True  → 多给的表没影响 SQL
  sql_equivalent=False → 两侧 SQL 都执行取数，看谁对（那 1 题 k5 大概率缺原料）

额度不足时会自动记录 error 并跳过，不中断（复用 repick_e2e 的容错思路）。

用法
----
  E:/dify实战/excel2mysql/.venv/Scripts/python.exe -m plugins.nl2s.tests.eval_k_sweep_e2e \
      --layer flip --json results/runs/20261124-k-sweep-e2e.json
  # 额度恢复后想看全部差异题：加 --layer all-diff
"""
import argparse
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.getcwd())

from plugins.nl2s import db as DB                     # noqa: E402
from plugins.nl2s import plugin as P                  # noqa: E402
from plugins.nl2s import prompt_builder as PB         # noqa: E402
from plugins.nl2s.tests.eval_primary_e2e import normalize   # noqa: E402

DEF_K5 = "results/runs/20261124-cq-k5-clean.json"
DEF_K6 = "results/runs/20261124-cq-k6-clean.json"


def local_generate_sql(prompt, model, base):
    """走本地 Ollama /api/chat（OpenAI 兼容语义），返回 SQL 文本。

    think:false 必须带——qwen3.5 默认把推理塞进 thinking 通道，content 会是空串
    （实测：不加时 content=''、加后 content='SELECT 1'）。
    """
    import urllib.request
    payload = {"model": model, "stream": False, "think": False,
               "messages": [{"role": "user", "content": prompt}],
               "options": {"temperature": 0, "num_predict": 160}}
    req = urllib.request.Request(
        base.rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        out = json.loads(r.read().decode())
    return (out.get("message") or {}).get("content") or ""


def classify(d5, d6):
    """→ (same, minor, flip) 三层，每层是 (q, gt, k5_tables, k6_tables, ...)"""
    m6 = {r["q"]: r for r in d6["rows"]}
    same, minor, flip = [], [], []
    for r in d5["rows"]:
        r6 = m6.get(r["q"])
        if not r6:
            continue
        a, b, g = set(r["b_tables"]), set(r6["b_tables"]), set(r["gt"])
        rec = {"q": r["q"], "gt": r["gt"],
               "k5_tables": r["b_tables"], "k6_tables": r6["b_tables"],
               "k5_hit": r["b"]["hit"], "k6_hit": r6["b"]["hit"],
               "k5_missing": sorted(g - a), "k6_missing": sorted(g - b),
               "k5_noise": sorted(a - g), "k6_noise": sorted(b - g)}
        if a == b:
            same.append(rec)
        elif r["b"]["hit"] != r6["b"]["hit"]:
            flip.append(rec)
        else:
            minor.append(rec)
    return same, minor, flip


def main(argv=None):
    ap = argparse.ArgumentParser(description="k5/k6 e2e 差分（只跑候选不同的题）")
    ap.add_argument("--k5", default=DEF_K5)
    ap.add_argument("--k6", default=DEF_K6)
    ap.add_argument("--layer", default="flip", choices=("flip", "all-diff", "all"))
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="data/catalog")
    ap.add_argument("--json", default="results/runs/20261124-k-sweep-e2e.json")
    ap.add_argument("--dry-run", action="store_true", help="不调 LLM，只记录 prompt 差异")
    ap.add_argument("--local", action="store_true",
                    help="走本地 Ollama qwen3.5:4b（云端 402 时的替代通道）；"
                         "结果不可与云端模型直接对比，报告里须标注")
    ap.add_argument("--local-model", default="qwen3.5:4b-4k")
    ap.add_argument("--local-base", default="http://127.0.0.1:11434")
    args = ap.parse_args(argv)

    # 本地 4B 模型上下文小：prompt 预算从默认 6000 降到 2000（prompt_builder.py:19-26
    # 注释里就写着"本地 qwen3.5:4b 时代 2000 是硬约束，换云端才提到 6000"）。
    # 注意：build_prompt 的默认参数 max_chars=MAX_PROMPT_CHARS 在函数**定义时**绑定，
    # 运行期改模块常量无效——必须每次调用显式传 max_chars（踩过一次，见台账）。
    # 默认 6000（云端）。本地默认 4500：实测各预算下 k6 候选 6 张的放入情况——
    #   2000 → 1 张（差分完全失效）
    #   3500 → 5 张，**裁掉的正是 04_fact_order**（"本月"过滤所需），
    #           会把"选表差异"实验污染成"预算裁表"实验（踩过，见台账）
    #   4500 → 6 张全进、零裁剪 ← 保住完整候选的最小预算
    # 本地 qwen3.5:4b context 262144，4500 字符毫无压力。
    prompt_budget = 6000
    if args.local:
        prompt_budget = int(os.environ.get("NL2S_MAX_PROMPT_CHARS") or 4500)
        print("[本地模型] %s | prompt 上限 %d 字符（保住 k6 全部 6 张候选）" % (
            args.local_model, prompt_budget))

    d5 = json.load(open(args.k5, encoding="utf-8"))
    d6 = json.load(open(args.k6, encoding="utf-8"))
    same, minor, flip = classify(d5, d6)
    if args.layer == "flip":
        cases = flip
    elif args.layer == "all-diff":
        cases = minor + flip
    else:
        cases = same + minor + flip
    print("分层：完全相同 %d / 仅成员微调 %d / 命中翻转 %d → 本次跑 %d 题（%s）" % (
        len(same), len(minor), len(flip), len(cases), args.layer))

    rows = []
    t_all = time.time()
    for i, rec in enumerate(cases, 1):
        out = {"q": rec["q"], "gt": rec["gt"],
               "k5_tables": rec["k5_tables"], "k6_tables": rec["k6_tables"],
               "k5_hit": rec["k5_hit"], "k6_hit": rec["k6_hit"]}
        for side, tables in (("k5", rec["k5_tables"]), ("k6", rec["k6_tables"])):
            prompt, meta = PB.build_prompt(
                rec["q"], [(t, "") for t in tables], catalog_dir=args.catalog_dir,
                db=args.db, max_chars=prompt_budget)
            if args.dry_run:
                out[side + "_sql"] = ""
                out[side + "_error"] = "dry-run"
            else:
                try:
                    if args.local:
                        out[side + "_sql"] = local_generate_sql(
                            prompt, args.local_model, args.local_base)
                    else:
                        gen = P.generate_sql(prompt)
                        out[side + "_sql"] = gen[0] if isinstance(gen, (tuple, list)) else gen
                    out[side + "_error"] = ""
                except Exception as e:      # noqa: BLE001
                    out[side + "_sql"] = ""
                    out[side + "_error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
            out[side + "_chars"] = meta.get("prompt_chars")
            out[side + "_tables_in_prompt"] = meta.get("tables_in_prompt")
            # 必须记录裁表：3500 预算曾静默裁掉 04_fact_order，污染对照
            out[side + "_tables_dropped"] = meta.get("tables_dropped") or []
        both = not out["k5_error"] and not out["k6_error"]
        out["sql_equivalent"] = (normalize(out["k5_sql"]) == normalize(out["k6_sql"])) if both else None
        out["exec"] = None
        if both and not out["sql_equivalent"]:
            ex = {}
            for side in ("k5", "k6"):
                try:
                    r_, c_, err = DB.execute(out[side + "_sql"], args.db, max_rows=10)
                    ex[side] = {"rows": r_, "cols": c_, "error": err}
                except Exception as e:      # noqa: BLE001
                    ex[side] = {"rows": None,
                                "error": "%s: %s" % (type(e).__name__, str(e)[:160])}
            out["exec"] = ex
        rows.append(out)
        flag = ("等价" if out["sql_equivalent"] else "不同"
                if out["sql_equivalent"] is not None else "未测")
        print("[%d/%d] %-38s %s (k5 %d张→k6 %d张)" % (
            i, len(cases), rec["q"][:38], flag,
            len(rec["k5_tables"]), len(rec["k6_tables"])))

    n = len(rows)
    n_eq = sum(1 for r in rows if r["sql_equivalent"] is True)
    n_diff = sum(1 for r in rows if r["sql_equivalent"] is False)
    n_err = n - n_eq - n_diff
    summary = {"layer": args.layer, "pool": {"same": len(same), "minor": len(minor),
                                             "flip": len(flip)},
               "cases": n, "sql_equivalent": n_eq, "sql_different": n_diff,
               "not_measured": n_err, "dry_run": bool(args.dry_run),
               "llm": ("local:%s" % args.local_model) if args.local else "cloud:deepseek-flash",
               "note": ("本地 4B 模型结果仅作方向性参考，不可与云端 SQL 正确率直接对比"
                        if args.local else ""),
               "elapsed_s": int(time.time() - t_all)}
    print("\n=== 汇总 ===")
    print("跑 %d 题 | SQL 等价 %d | 不同 %d | 未测 %d" % (n, n_eq, n_diff, n_err))
    if n_err:
        from collections import Counter
        print("未测原因：%s" % dict(Counter(
            (r["k5_error"] or r["k6_error"]).split(":")[0]
            for r in rows if r["k5_error"] or r["k6_error"])))

    report = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "src": {"k5": args.k5, "k6": args.k6}, "summary": summary, "rows": rows}
    p = args.json if os.path.isabs(args.json) else os.path.join(os.getcwd(), args.json)
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("报告：%s" % args.json)
    try:
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True).stdout.strip()
    except Exception:    # noqa: BLE001
        commit = ""
    with open("results/test_runs.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "ts": report["generated_at"], "suite": "k_sweep_e2e",
            "commit": commit,
            "scope": "layer=%s pool=%d/%d/%d cases=%d" % (
                args.layer, len(same), len(minor), len(flip), n),
            "result": "eq=%d diff=%d unmeasured=%d" % (n_eq, n_diff, n_err),
            "json": args.json}, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
