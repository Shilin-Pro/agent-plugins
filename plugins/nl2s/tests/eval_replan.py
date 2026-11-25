# -*- coding: utf-8 -*-
"""verify → re-plan 闭环：结果被判"不可信"时能否重新规划出正确的 SQL。

背景（2026-11-24）：修复前只有 **SQL 报错** 才重试（`repair_sql`），
「跑通了但结果不对」直接交给用户——实测 130 条成功查询里 13 条是 0 行，
全部报 ok。新增 `replan_sql` 后，这条边补上了：

    执行 → verify → 判定 blocked → 带结论重新生成 → 再执行 → 再 verify

本文件验证**重规划能力本身**（真 LLM，不进离线回归），不依赖模型随机性：
直接喂一条「少了 parent_id 那一层」的错 SQL，看它能不能改对。

跑法：
    python -m plugins.nl2s.tests.eval_replan
"""
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(
    os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, ROOT)

from plugins.nl2s import plugin as P            # noqa: E402
from plugins.nl2s import db as dbmod           # noqa: E402
from plugins.nl2s import verify as V           # noqa: E402
from plugins.nl2s import metrics as M          # noqa: E402

DB = "excel_import"

CASES = [
    {
        "id": "rp-01",
        "question": "家用电器有哪些",
        # 少了 parent_id 那一层：家用电器是 level=1 父分类，商品挂在子分类下
        "bad_sql": ("SELECT p.product_name FROM excel_import.03_dim_product p "
                    "JOIN excel_import.01_dim_category c "
                    "ON p.category_id = c.category_id "
                    "WHERE c.category_name = '家用电器' LIMIT 100"),
        "expect_rows_gt": 0,
        "why": "实测这道题原本稳定返回 0 行（分类是父分类，要按 parent_id 展开）",
    },
]


def run_case(case):
    q = case["question"]
    # run_prompt 返回 (prompt_text, meta)，不是裸字符串——
    # 传错会把 tuple 塞进 messages.content，服务端直接 422。
    prompt, _pmeta = P.run_prompt(q, os.path.join(ROOT, "data", "catalog"), DB,
                                  ["01_dim_category", "03_dim_product"], [], 100)
    # 先确认坏 SQL 确实是 0 行（否则这个用例没意义）
    r0, _c0, e0 = dbmod.execute(case["bad_sql"], DB, max_rows=100)
    v0 = V.check(q, case["bad_sql"], r0, db=DB, sem=M.load(DB), max_rows=100)

    t0 = time.time()
    sql2, ms = P.replan_sql(prompt, case["bad_sql"], v0.get("summary"),
                            timeout_s=60)
    r2, _c2, e2 = dbmod.execute(sql2, DB, max_rows=100) if sql2 else ([], None, "空")
    v2 = V.check(q, sql2, r2, db=DB, sem=M.load(DB), max_rows=100)
    return {
        "id": case["id"], "question": q,
        "before_rows": len(r0), "before_verdict": (v0.get("summary") or "")[:80],
        "before_blocked": v0["blocked"],
        "replanned_sql": sql2, "replan_ms": ms, "exec_error": str(e2 or ""),
        "after_rows": len(r2), "after_blocked": v2["blocked"],
        "after_issues": [i["code"] for i in v2["issues"]],
        "ms": int((time.time() - t0) * 1000),
        "fixed": bool(sql2) and not e2 and len(r2) > case["expect_rows_gt"] - 1,
    }


def main():
    print("verify → re-plan 能力验证（真 LLM，db=%s）" % DB)
    print("=" * 74)
    rows = []
    for case in CASES:
        r = run_case(case)
        rows.append(r)
        print("\n[%s] %s  %s" % (r["id"], "✓" if r["fixed"] else "✗", r["question"]))
        print("  为什么用它：%s" % case["why"])
        print("  重规划前：%d 行，blocked=%s" % (r["before_rows"], r["before_blocked"]))
        print("            判定：%s" % r["before_verdict"])
        print("  新 SQL：%s" % (r["replanned_sql"] or "(空)")[:260].replace("\n", " "))
        print("  重规划后：%d 行，blocked=%s，issues=%s（%dms）"
              % (r["after_rows"], r["after_blocked"], r["after_issues"], r["replan_ms"]))
        if r["exec_error"]:
            print("  执行错误：%s" % r["exec_error"][:120])

    n = sum(1 for r in rows if r["fixed"])
    print("\n" + "=" * 74)
    print("修好 %d/%d" % (n, len(rows)))
    return 0 if n == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
