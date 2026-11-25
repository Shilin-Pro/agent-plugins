# -*- coding: utf-8 -*-
"""多轮对话端到端：真 LLM + 真库，验证"聊得起来"。

不是单测——它跑整条链路（改写 → 决策 → nl2s → SQL → 总结），
用来证明"省略式问句在有关上文时能正确补全维度"。

跑法：
    python -m platform_app.tests.eval_multiturn
    python -m platform_app.tests.eval_multiturn --json results/runs/<id>.json

判定：看生成的 SQL 里 GROUP BY 的维度是否承接了上文。
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from platform_app import context as C          # noqa: E402
from plugins.nl2s import plugin as P           # noqa: E402

DB = "excel_import"

# 每个场景：先跑第 1 轮拿到真实结果，再把结果当上文问第 2 轮。
# expect 是"第 2 轮 SQL 里必须出现的维度列"，用来判断有没有接住上文。
SCENARIOS = [
    {
        "name": "维度承接",
        "turn1": "每个城市有多少订单",
        "turn2": "按销售额排序",
        "expect": "receiver_city",
        "why": "不承接会 GROUP BY product_name（实测）",
    },
    {
        "name": "时间下钻",
        "turn1": "每个城市有多少订单",
        "turn2": "换成上个月",
        "expect": "order_time",
        "why": "不承接会丢掉时间过滤",
    },
    {
        "name": "指标替换",
        "turn1": "每个城市有多少订单",
        "turn2": "换成销售额",
        "expect": "receiver_city",
        "why": "指标变了但维度要留",
    },
    {
        "name": "换话题（不该被污染）",
        "turn1": "每个城市有多少订单",
        "turn2": "帮我看看售后",
        "expect": "refund",
        "why": "新指令带自己的实体，不能被上文吃掉",
    },
]


def ask(db, q):
    t0 = time.time()
    env = P.run({"db": db, "question": q}, {"timeout_s": 90})
    d = env.get("data") or {}
    return {
        "ok": env.get("ok"),
        "sql": (d.get("generated_sql") or d.get("sql") or ""),
        "rows": len(d.get("rows") or []),
        "ms": int((time.time() - t0) * 1000),
        "error": (env.get("error") or {}).get("message") if isinstance(env.get("error"), dict) else "",
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    out = []
    print("多轮对话端到端（db=%s）" % args.db)
    print("=" * 74)
    for sc in SCENARIOS:
        r1 = ask(args.db, sc["turn1"])
        if not r1["ok"]:
            print("[跳过] %s 第1轮失败：%s" % (sc["name"], r1["error"]))
            continue
        # 用第 1 轮的真实结果当上文
        hist = [
            {"role": "user", "content": sc["turn1"]},
            {"role": "assistant", "content": "查到了 %d 行。" % r1["rows"],
             "meta": {"envelope": {"data": {"rows": [{"_preview": "..."}],
                                            "columns": []}}}},
        ]
        rewritten = C.rewrite_followup(sc["turn2"], hist)
        win = C.build_window(hist, is_followup=(rewritten != sc["turn2"]))
        r2 = ask(args.db, rewritten)

        hit = sc["expect"].lower() in (r2["sql"] or "").lower()
        # 对照：同一句不带上文
        r2_bare = ask(args.db, sc["turn2"])
        bare_hit = sc["expect"].lower() in (r2_bare["sql"] or "").lower()

        print("\n[%s] %s" % (sc["name"], sc["why"]))
        print("  第1轮 %-24r → %d 行" % (sc["turn1"], r1["rows"]))
        print("  第2轮 %-24r → %s" % (sc["turn2"], "改写" if rewritten != sc["turn2"] else "原样"))
        if rewritten != sc["turn2"]:
            print("        实际发送：%r" % rewritten)
        print("  带上文 SQL : %s" % (r2["sql"][:170].replace("\n", " ") or "(无)"))
        print("  不带上文SQL: %s" % (r2_bare["sql"][:170].replace("\n", " ") or "(无)"))
        print("  判定：带上文 %s / 裸问 %s（期望列 %s）"
              % ("✓" if hit else "✗", "✓" if bare_hit else "✗", sc["expect"]))
        out.append({"scenario": sc["name"], "turn1": sc["turn1"],
                    "turn2": sc["turn2"], "rewritten": rewritten,
                    "window_chars": win["stats"]["history_chars"],
                    "sql_with_ctx": r2["sql"], "sql_bare": r2_bare["sql"],
                    "expect": sc["expect"], "hit_with_ctx": hit,
                    "hit_bare": bare_hit, "ms": r2["ms"]})

    if out:
        n_with = sum(1 for r in out if r["hit_with_ctx"])
        n_bare = sum(1 for r in out if r["hit_bare"])
        print("\n" + "=" * 74)
        print("接住上文：%d/%d    裸问对照：%d/%d" % (n_with, len(out), n_bare, len(out)))
        if args.json:
            os.makedirs(os.path.dirname(args.json) or ".", exist_ok=True)
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump({"db": args.db, "rows": out,
                           "hit_with_ctx": n_with, "hit_bare": n_bare,
                           "total": len(out)}, f, ensure_ascii=False, indent=2)
            print("已写 %s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
