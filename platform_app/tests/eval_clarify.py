# -*- coding: utf-8 -*-
"""澄清行为端到端：主 LLM 在"语义不全"时该不该问、怎么问。

对应 `orchestrator/router.py` 的 DECISION_SYSTEM 规则 6/7（2026-11-24 新增）：

  6. ① 先检索会话上下文；② 上下文里有就补全执行，不反问；
     ③ 确实没有才问，一次只问真正缺的那一项并给可选项；④ 用户答完直接执行。
  7. 只有"连查什么都不知道"才提问；能推断的先查一次并说明假设。

改这条 prompt 的原因是旧版规则 3「拿不准就不调插件，说明需要什么信息」
把"问用户"变成了默认动作——模型一遇省略句就反问，且问得很泛
（「请告诉我库名，以及按什么维度排序」）。

跑法（真 LLM，约 10s）：
    python -m platform_app.tests.eval_clarify
    python -m platform_app.tests.eval_clarify --json results/runs/<id>.json

不进离线回归（要花云端调用），改动 prompt 后手动跑。
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from orchestrator import main as om          # noqa: E402

DB = "excel_import"

# 判断"回答里有没有给出可选项"——规则 6③ 要求给例子让用户一句话答完
GUIDE_WORDS = ("指标", "维度", "库", "城市", "商品", "订单", "销售额", "时间",
               "比如", "例如", "如「", "按")

CASES = [
    {
        "id": "cl-01",
        "name": "零信息：该问，且要给可选项",
        "query": "查一下",
        "history": [],
        "expect_call": False,
        "why": "旧版只问「请告诉我库名」，新版要给出指标/维度/库三类例子",
    },
    {
        "id": "cl-02",
        "name": "有上文缺指标：能推断就直接查",
        "query": "按城市排一下",
        "history": [
            {"role": "user", "content": "每个城市有多少订单"},
            {"role": "assistant", "content": "深圳 120，广州 88，上海 64"},
        ],
        "expect_call": True,
        "expect_sql": "receiver_city",
        "why": "上文有维度（城市）和指标（订单数），规则 7：能推断的先查再说明假设",
    },
    {
        "id": "cl-03",
        "name": "有上文且够用：直接查，不反问",
        "query": "按销售额排序（承接上文：每个城市有多少订单）",
        "history": [],
        "expect_call": True,
        "expect_sql": "receiver_city",
        "why": "承接后语义完整，规则 6②：不许反问",
    },
    {
        "id": "cl-04",
        "name": "换话题：不该被上文带偏",
        "query": "帮我看看售后",
        "history": [
            {"role": "user", "content": "每个城市有多少订单"},
            {"role": "assistant", "content": "深圳 120，广州 88，上海 64"},
        ],
        "expect_call": True,
        "expect_sql": "refund",
        "why": "新指令带自己的实体，改写层已拦（test_context_window 锁住），"
               "这里验证决策层也没被上文带走",
    },
]


def _sql_of(res):
    """尽力取到真 SQL。

    `envelope.data.sql` 可能是脱敏占位（`"<str>"`），所以先看 trace.steps
    里每一步的 data，再退回 envelope。
    """
    tr = res.get("trace")
    for step in (getattr(tr, "steps", None) or []):
        d = getattr(step, "data", None)
        if isinstance(d, dict):
            s = d.get("sql") or d.get("generated_sql")
            if s and s != "<str>":
                return str(s)
    env = res.get("envelope") or {}
    data = (env.get("data") or {}) if isinstance(env, dict) else {}
    s = data.get("sql") or data.get("generated_sql") or ""
    return "" if s == "<str>" else str(s)


def run_one(case):
    t0 = time.time()
    res = om.handle(case["query"], only_plugins=("nl2s",), inproc=True,
                    default_db=DB, allowed_dbs=(DB,), allow_retry=True,
                    history=case["history"], context_hint="",
                    rule_router=True, timeout_s=90)
    ms = int((time.time() - t0) * 1000)
    answer = str(res.get("answer") or "")
    env = res.get("envelope") or {}
    sql = _sql_of(res)
    called = bool(env)

    ok = True
    notes = []
    if called != case["expect_call"]:
        ok = False
        notes.append("期望%s插件，实际%s" % (
            "调" if case["expect_call"] else "不调", "调了" if called else "没调"))
    want = case.get("expect_sql")
    # 判据看"SQL + 回答"合起来：SQL 取不到时，回答里的表格列名同样能证明
    probe = (sql + " " + answer).lower()
    if ok and want and called and want.lower() not in probe:
        ok = False
        notes.append("SQL/回答里都没有 %s" % want)
    if not called:
        hits = [w for w in GUIDE_WORDS if w in answer]
        if len(hits) < 2:
            ok = False
            notes.append("提问太泛（只命中引导词 %s）" % hits)
    return {"id": case["id"], "name": case["name"], "query": case["query"],
            "called": called, "sql": sql, "answer": answer[:400],
            "ms": ms, "ok": ok, "notes": "; ".join(notes)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    print("澄清行为端到端（真 LLM，db=%s）" % DB)
    print("=" * 74)
    rows = []
    for case in CASES:
        r = run_one(case)
        rows.append(r)
        print("\n[%s] %s  %s" % (r["id"], "✓" if r["ok"] else "✗", r["name"]))
        print("  问：%r" % r["query"])
        print("  调插件：%s   %dms" % ("是" if r["called"] else "否", r["ms"]))
        print("  SQL：%s" % (r["sql"][:150].replace("\n", " ")
                            or ("(未暴露，看回答)" if r["called"] else "(没查)")))
        print("  答：%s" % r["answer"][:200].replace("\n", " "))
        print("  为什么这样期望：%s" % case["why"])
        if r["notes"]:
            print("  ⚠️ %s" % r["notes"])

    n = sum(1 for r in rows if r["ok"])
    print("\n" + "=" * 74)
    print("通过 %d/%d" % (n, len(rows)))
    if args.json:
        os.makedirs(os.path.dirname(args.json) or ".", exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"db": DB, "rows": rows, "pass": n,
                       "total": len(rows)}, f, ensure_ascii=False, indent=2)
        print("已写 %s" % args.json)
    return 0 if n == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
