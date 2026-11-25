"""主表仲裁 e2e 验证：A/B 两种主表 → 生成的 SQL 是否真的不同。

背景：eval_primary_ab 量的是"选表层 Top1"，但 prompt_builder 会把**全部候选表**
（k=6/max_tables=6）都塞进 prompt，模型可能自己从表内容里选对表，此时主表顺序
对最终 SQL 无影响。本脚本直接生成 A/B 两份 prompt 各跑一次 SQL 生成，
再对真正不同的 SQL 执行取数，验证仲裁是否真改变了最终答案。

用法：
  E:/dify实战/excel2mysql/.venv/Scripts/python.exe -m plugins.nl2s.tests.eval_primary_e2e \
      --json results/runs/20261124-ab-e2e.json

数据来源：results/runs/20261124-ab-llm.json 里 fired 且判出 primary 的题。
只跑触发子集（未触发题 A/B 完全相同，无需重复验证）。
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.getcwd())

from plugins.nl2s import selector as S, prompt_builder as PB, plugin as P, db as DB

_DEF_SRC = "results/runs/20261124-ab-llm.json"
_DEF_OUT = "results/runs/20261124-ab-e2e.json"


def normalize(sql):
    """规范化到'语义等价'：忽略大小写/反引号/分号/空白/表别名/AS 别名。"""
    s = str(sql or "").strip().rstrip(";")
    s = s.replace("`", "").lower()
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\bas\s+[a-z_][a-z0-9_]*\b", "", s)   # AS alias
    s = re.sub(r"\b[a-z_][a-z0-9_]*\.", "", s)        # t.col / schema.col
    return s.strip()


def main(argv=None):
    ap = argparse.ArgumentParser(description="主表仲裁 e2e（A/B SQL 真对照）")
    ap.add_argument("--src", default=_DEF_SRC)
    ap.add_argument("--json", default=_DEF_OUT)
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="data/catalog")
    from .local_llm import add_local_args, patch_local, describe   # noqa: E402
    add_local_args(ap)
    args = ap.parse_args(argv)
    patch_local(args, P, "generate_sql")

    src = json.load(open(args.src, encoding="utf-8"))
    cases = [r for r in src["rows"] if r.get("fired") and r.get("b_primary")]
    idx = S.load_index(args.catalog_dir, args.db)
    glo = S.load_glossary(args.catalog_dir, args.db)
    rel = S.load_relations(args.catalog_dir, args.db)

    rows = []
    for r in cases:
        q = r["q"]
        rec = {"q": q, "gate": r.get("gate"), "a_primary": r.get("a_primary"),
               "b_primary": r.get("b_primary")}
        for side, ov in (("a", None), ("b", r["b_primary"])):
            d = S.select_tables_detail(q, idx, glossary=glo, relations=rel,
                                       k=6, max_tables=6, primary_override=ov)
            prompt, meta = PB.build_prompt(
                q, [(t, "") for t in d["tables"]], catalog_dir=args.catalog_dir,
                db=args.db, glossary_hits=d["glossary"],
                join_hints=d["join_hints"])
            t0 = time.time()
            out = P.generate_sql(prompt)
            sql = out[0] if isinstance(out, (tuple, list)) else out
            rec[side + "_sql"] = sql
            rec[side + "_tables"] = d["tables"]
            rec[side + "_primary"] = d["primary"]
            rec[side + "_prompt_chars"] = meta.get("prompt_chars")
            rec[side + "_ms"] = int((time.time() - t0) * 1000)
        rec["sql_identical_raw"] = rec["a_sql"] == rec["b_sql"]
        rec["sql_equivalent"] = normalize(rec["a_sql"]) == normalize(rec["b_sql"])
        # 真正不同 → 执行两条 SQL 对比取数（这才是"最终答案变没变"）
        rec["exec"] = None
        if not rec["sql_equivalent"]:
            ex = {}
            for side in ("a", "b"):
                try:
                    rows_, _cols, err = DB.execute(rec[side + "_sql"], args.db, max_rows=10)
                    ex[side] = {"rows": rows_, "error": err}
                except Exception as e:  # noqa: BLE001
                    ex[side] = {"rows": None, "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
            rec["exec"] = ex
        rows.append(rec)
        flag = "等价" if rec["sql_equivalent"] else "不同"
        print("%-44s %s" % (q[:44], flag))

    n = len(rows)
    n_diff = sum(1 for r in rows if not r["sql_equivalent"])
    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "src": args.src, "db": args.db, "k": 6, "max_tables": 6,
        "note": "prompt 放入全部候选表，模型可自行选表；Top1 变化未必传导到 SQL",
        "llm": describe(args),
        "summary": {
            "fired_cases": n,
            "sql_equivalent": n - n_diff,
            "sql_substantively_different": n_diff,
        },
        "rows": rows,
    }
    os.makedirs(os.path.dirname(args.json) or ".", exist_ok=True)
    with open(args.json, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print("\n触发 %d 题：SQL 等价 %d，真正不同 %d → %s" % (n, n - n_diff, n_diff, args.json))

    # 台账：只追加不改写（项目约定）
    led = "results/test_runs.jsonl"
    try:
        import subprocess
        commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True).stdout.strip()
    except Exception:  # noqa: BLE001
        commit = ""
    entry = {"ts": report["generated_at"], "suite": "primary_ab_e2e",
             "commit": commit, "scope": "fired=%d diff=%d" % (n, n_diff),
             "json": args.json}
    os.makedirs(os.path.dirname(led) or ".", exist_ok=True)
    with open(led, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
