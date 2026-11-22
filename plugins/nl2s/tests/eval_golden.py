# -*- coding: utf-8 -*-
"""真实问法集 + pass^k 评测（审计 P0-2）。

为什么不能用现有 200 题当对外基线
--------------------------------
`eval_metrics_200` 的题是**自己编的**（20 场景 × 5 问法 + 20 反例），
它锁的是"指标路径别退化"，但有两个硬伤：
  1. 只有指标路径，覆盖不到自由 SQL 生成；
  2. 单次通过即算通过——LLM 温度抖动下，"这次对下次错"会被判成对的。

本评测做三件事
--------------
  1. 用例来自 `data/eval/<db>/golden_cases.jsonl`，一行一题，
     带**独立写的黄金 SQL**（不复用被测链路），黄金值运行时现算；
  2. **pass^k**：同一题重复跑 k 次（默认 3），k 次全部正确才算通过。
     单次通过率高但抖动的题会被这个口径暴露出来；
  3. 同时报"回归集(200 题)"与"真实问法集(pass^k)"两套数，不混用。

用例格式（JSONL，一行一题）
--------------------------
{"id": "q001",
 "question": "上个月销售额是多少",
 "db": "excel_import",
 "golden_sql": "SELECT ROUND(SUM(paid_amount),2) FROM 04_fact_order WHERE ...",
 "compare": "scalar",          // scalar | rows | set
 "note": "取自客服真实提问 2026-05"}

compare 语义（scalar / oneof / rows / set）：
  scalar  结果只有一个数（或一行一列）→ 数值/字符串相等
  rows    结果行的多重集合相同（顺序无关）
  set     结果集合相同（忽略重复与顺序）
  oneof   期望行是「并列正确答案集」，实际命中其一即可（排名题常用）

跑法：
    python -m plugins.nl2s.tests.eval_golden                       # 默认 k=3
    python -m plugins.nl2s.tests.eval_golden --k 1 --limit 5       # 冒烟
    python -m plugins.nl2s.tests.eval_golden --json results/golden.json
    python -m plugins.nl2s.tests.eval_golden --strict              # 有失败就 exit 1
"""
import argparse
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

# __file__ = agent-plugins/plugins/nl2s/tests/eval_golden.py
# 上跳 4 层才是 agent-plugins（tests → nl2s → plugins → agent-plugins）
AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
EVAL_DIR = os.path.join(AGENT_ROOT, "data", "eval")
DEFAULT_K = 3
_TOL = 1e-6


# ---------------------------------------------------------------- 用例加载

def cases_path(db, root=None):
    return os.path.join(root or EVAL_DIR, db, "golden_cases.jsonl")


def load_cases(db=None, root=None):
    """读 JSONL。db=None 时读所有库目录。坏行跳过并记录。"""
    root = root or EVAL_DIR
    dbs = [db] if db else sorted(
        d for d in (os.listdir(root) if os.path.isdir(root) else [])
        if os.path.isdir(os.path.join(root, d)))
    out, bad = [], []
    for d in dbs:
        p = cases_path(d, root)
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    c = json.loads(line)
                except ValueError as e:
                    bad.append({"file": p, "line": i, "error": str(e)})
                    continue
                c.setdefault("db", d)
                if not c.get("question") or not c.get("golden_sql"):
                    bad.append({"file": p, "line": i,
                                "error": "缺 question 或 golden_sql"})
                    continue
                c.setdefault("id", "%s-%03d" % (d, len(out) + 1))
                c.setdefault("compare", "scalar")
                out.append(c)
    return out, bad


# ---------------------------------------------------------------- 值比较

def _norm_cell(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, (int, float)):
        return round(float(v), 6)
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).decode("utf-8", "replace")
    s = str(v).strip()
    try:
        return round(float(s), 6)
    except ValueError:
        return s


def _norm_rows(rows):
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append(tuple(_norm_cell(r[k]) for k in sorted(r)))
        elif isinstance(r, (list, tuple)):
            out.append(tuple(_norm_cell(x) for x in r))
        else:
            out.append((_norm_cell(r),))
    return out


def _scalar_of(rows):
    """从结果里取"那个答案"。

    为什么不能直接取第一列：排名/极值题的答案列经常不是第一列。模型常写
    `SELECT p.product_id, p.product_name, p.stock_qty ... ORDER BY stock_qty DESC`，
    取第一列就拿到 ID（如 2005.0）而不是名称 —— 产品其实答对了，评测却判错。
    2026-11-22 实测：这条让 pass^3 从 100% 假跌到 75%。

    规则：单行多列时，优先取**第一个非 id 列**；全是 id 才退回第一列。
    """
    if not rows:
        return None
    r = rows[0]
    if isinstance(r, dict):
        keys = list(r.keys())
        if len(keys) == 1:
            return _norm_cell(r[keys[0]])
        for k in keys:
            if not k.lower().endswith("_id") and k.lower() != "id":
                return _norm_cell(r[k])
        return _norm_cell(r[keys[0]])
    if isinstance(r, (list, tuple)):
        return _norm_cell(r[0]) if r else None
    return _norm_cell(r)


def compare(expect_rows, got_rows, mode="scalar"):
    """返回 (same: bool, detail: str)。

    mode:
      scalar  单值比较
      oneof   期望是一组**并列正确答案**，实际值落在其中任一即通过
              （排名类问题常有并列第一，单值比较会随机抖动）
      rows    行多重集合比较
      set     行集合比较
    """
    if mode == "oneof":
        allowed = {_scalar_of([r]) for r in (expect_rows or [])}
        got = _scalar_of(got_rows)
        return got in allowed, "实际 %r 是否在并列集 %r 中" % (got, sorted(
            x for x in allowed if x is not None)[:6])
    if mode == "scalar":
        a, b = _scalar_of(expect_rows), _scalar_of(got_rows)
        if isinstance(a, float) and isinstance(b, float):
            same = abs(a - b) <= max(_TOL, abs(a) * 1e-6)
        else:
            same = a == b
        return same, "期望 %r 实际 %r" % (a, b)
    ea, ga = _norm_rows(expect_rows), _norm_rows(got_rows)
    if mode == "set":
        sa, sg = set(ea), set(ga)
        return sa == sg, "期望 %d 项 实际 %d 项（差异 %d）" % (
            len(sa), len(sg), len(sa ^ sg))
    # rows（多重集合，顺序无关）
    from collections import Counter
    ca, cg = Counter(ea), Counter(ga)
    return ca == cg, "期望 %d 行 实际 %d 行（差异 %d 行）" % (
        len(ea), len(ga), sum((ca - cg).values()) + sum((cg - ca).values()))


# ---------------------------------------------------------------- 单次尝试

def _golden_value(case):
    """执行黄金 SQL 拿期望值。返回 (rows, error)。"""
    from plugins.nl2s import db as dbmod
    try:
        rows, _cols, err = dbmod.execute(case["golden_sql"], case["db"], 500)
    except Exception as e:  # noqa: BLE001
        return None, "%s: %s" % (type(e).__name__, e)
    if err:
        return None, err
    return rows, None


def _run_once(case):
    """跑一次被测链路。返回 (rows, error)。"""
    from plugins.nl2s import plugin as nl2s
    try:
        env = nl2s.run({"db": case["db"], "question": case["question"]},
                       {"timeout_s": 180})
    except Exception as e:  # noqa: BLE001
        return None, "%s: %s" % (type(e).__name__, e)
    if not isinstance(env, dict) or not env.get("ok"):
        err = (env or {}).get("error") or {}
        return None, "%s: %s" % (err.get("code") or "FAIL",
                                 (err.get("message") or "")[:200])
    d = env.get("data") or {}
    return d.get("rows") or [], None


def evaluate(cases, k=DEFAULT_K, golden_fn=None, run_fn=None, progress=None):
    """对每题跑 k 次，统计 pass^1 / pass^k。

    返回 {"total","passed_at_1","passed_at_k","cases":[{…}],"k"}
    """
    golden_fn = golden_fn or _golden_value
    run_fn = run_fn or _run_once
    out = []
    for i, case in enumerate(cases, 1):
        expect, gerr = golden_fn(case)
        rec = {"id": case.get("id"), "db": case.get("db"),
               "question": case["question"], "k": k,
               "golden_error": gerr, "attempts": []}
        if gerr:
            rec["passed_at_k"] = False
            rec["skipped"] = "黄金 SQL 执行失败"
            out.append(rec)
            if progress:
                progress(i, len(cases), rec)
            continue
        oks = 0
        for _ in range(max(1, int(k))):
            rows, err = run_fn(case)
            if err:
                rec["attempts"].append({"ok": False, "error": err})
                continue
            same, detail = compare(expect, rows, case.get("compare") or "scalar")
            rec["attempts"].append({"ok": bool(same), "detail": detail})
            oks += 1 if same else 0
        rec["passed_at_1"] = bool(rec["attempts"]) and rec["attempts"][0]["ok"]
        rec["passed_at_k"] = oks == max(1, int(k))
        rec["ok_count"] = oks
        # 抖动 = 有对有错 —— 这正是 pass^k 要抓的
        rec["flaky"] = 0 < oks < max(1, int(k))
        out.append(rec)
        if progress:
            progress(i, len(cases), rec)
    ran = [r for r in out if not r.get("skipped")]
    return {"k": k, "total": len(out), "ran": len(ran),
            "passed_at_1": sum(1 for r in ran if r["passed_at_1"]),
            "passed_at_k": sum(1 for r in ran if r["passed_at_k"]),
            "flaky": sum(1 for r in ran if r.get("flaky")),
            "golden_failed": sum(1 for r in out if r.get("skipped")),
            "cases": out}


def summary(rep):
    ran = rep["ran"] or 1
    lines = []
    lines.append("真实问法集 pass^%d" % rep["k"])
    lines.append("  用例数        %d（黄金 SQL 失败 %d）"
                 % (rep["total"], rep["golden_failed"]))
    lines.append("  pass^1        %d/%d = %.1f%%"
                 % (rep["passed_at_1"], rep["ran"],
                    100.0 * rep["passed_at_1"] / ran))
    lines.append("  pass^%d        %d/%d = %.1f%%   ← 对外口径"
                 % (rep["k"], rep["passed_at_k"], rep["ran"],
                    100.0 * rep["passed_at_k"] / ran))
    if rep["flaky"]:
        lines.append("  ⚠ 抖动用例    %d 个（单次过、k 次不过 → pass^1 会高估）"
                     % rep["flaky"])
    bad = [r for r in rep["cases"] if not r.get("passed_at_k")]
    if bad:
        lines.append("  未通过：")
        for r in bad[:15]:
            reason = r.get("skipped") or (
                (r["attempts"][0].get("detail") or r["attempts"][0].get("error"))
                if r["attempts"] else "无结果")
            lines.append("    · %-14s %s → %s"
                         % (r["id"], (r["question"] or "")[:26], str(reason)[:90]))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="真实问法集 pass^k 评测")
    ap.add_argument("--db", default="", help="只跑指定库")
    ap.add_argument("--k", type=int, default=DEFAULT_K, help="重复次数（默认 3）")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 题（冒烟用）")
    ap.add_argument("--json", default="", help="报告写到文件")
    ap.add_argument("--strict", action="store_true",
                    help="pass^k 未达阈值就 exit 1（CI 用）")
    ap.add_argument("--min-rate", type=float, default=1.0,
                    help="--strict 时的 pass^k 下限（0~1，默认 1.0）")
    args = ap.parse_args(argv)

    cases, bad = load_cases(args.db or None)
    for b in bad[:5]:
        print("跳过坏用例：%s:%s %s" % (b["file"], b["line"], b["error"]))
    if not cases:
        print("没有用例。请先建 data/eval/<db>/golden_cases.jsonl")
        return 1 if args.strict else 0
    if args.limit:
        cases = cases[:args.limit]

    print("开始评测：%d 题 × %d 次（真实 LLM，预计较慢）" % (len(cases), args.k))
    t0 = time.time()

    def progress(i, n, rec):
        mark = "OK " if rec.get("passed_at_k") else "FAIL"
        print("  [%d/%d] %s %s %s" % (i, n, mark, rec["id"],
                                      (rec["question"] or "")[:30]))

    rep = evaluate(cases, k=args.k, progress=progress)
    rep["elapsed_s"] = round(time.time() - t0, 1)
    print("")
    print(summary(rep))
    print("  耗时          %.1fs" % rep["elapsed_s"])
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=2)
        print("报告：%s" % args.json)
    if args.strict:
        rate = (rep["passed_at_k"] / rep["ran"]) if rep["ran"] else 0.0
        if rate < args.min_rate:
            print("pass^k = %.1f%% < 下限 %.1f%%" % (rate * 100,
                                                     args.min_rate * 100))
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
