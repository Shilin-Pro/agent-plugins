# -*- coding: utf-8 -*-
"""运营看板：路由命中分布 / 分位延迟 / token 成本。

为什么单独一个命令
------------------
审计表（turn_trace）一直在攒数据，但只有"逐条排错"的用法。
要回答的是运营问题：

    - 多少比例的提问走了缓存/语义层，多少落到了 LLM？（决定成本模型）
    - P95 到底是多少？（决定 SLA 怎么写）
    - 这个月花了多少钱？（决定要不要限流）

这些数不需要前端，先做成命令行：能跑、能截图、能进周报。

用法：
    python -m platform_app.stats_report
    python -m platform_app.stats_report --days 30
    python -m platform_app.stats_report --json results/stats.json

成本口径：
    只有配置了 LLM_PRICE_IN / LLM_PRICE_OUT（元/百万 token）才计算，
    未配置时显示"未配置"，不显示 0——0 元会被误读成不花钱。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from platform_app import store as storemod  # noqa: E402

DATA_DIR = os.environ.get("PLATFORM_DATA_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "platform")


def _bar(n, total, width=28):
    if not total:
        return ""
    return "#" * max(1, int(round(width * n / float(total))))


def print_report(s):
    print("=" * 66)
    print("运营看板  最近 %d 天  %d 轮对话" % (s["days"], s["turns"]))
    print("=" * 66)
    if not s["turns"]:
        print("这段时间没有轨迹数据。先用平台问几次，或检查 PLATFORM_DATA_DIR。")
        return
    n = s["turns"]

    print("\n[路由命中分布]  走了哪条路")
    for k, v in s["by_path"].items():
        print("  %-18s %5d  %5.1f%%  %s" % (k, v, v * 100.0 / n, _bar(v, n)))

    print("\n[LLM 跳数]  0 = 纯缓存/语义层，不花钱")
    for k, v in s["llm_hops"].items():
        print("  %-18s %5d  %5.1f%%  %s" % (k + " 跳", v, v * 100.0 / n, _bar(v, n)))

    print("\n[结果状态]")
    for k, v in s["by_status"].items():
        print("  %-18s %5d  %5.1f%%" % (k, v, v * 100.0 / n))

    print("\n[插件分布]")
    for k, v in s["by_plugin"].items():
        print("  %-18s %5d  %5.1f%%" % (k, v, v * 100.0 / n))

    p = s["percentiles_ms"]
    print("\n[延迟]  单位 ms")
    print("  P50 %-6d P95 %-6d P99 %-6d 平均 %d" % (p["p50"], p["p95"], p["p99"], p["avg"]))

    print("\n[成本]")
    print("  prompt token     %d" % s["prompt_tokens"])
    print("  completion token %d" % s["completion_tokens"])
    print("  合计 token       %d" % s["total_tokens"])
    if s["price_configured"]:
        print("  估算费用         %.4f 元" % (s["est_cost_cny"] or 0))
        if s["turns"]:
            print("  单轮平均         %.4f 元" % ((s["est_cost_cny"] or 0) / s["turns"]))
    else:
        print("  估算费用         未配置（设 LLM_PRICE_IN / LLM_PRICE_OUT，元/百万 token）")
    print()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7, help="统计最近多少天，默认 7")
    ap.add_argument("--db", default=os.path.join(DATA_DIR, "platform.db"))
    ap.add_argument("--json", default="", help="同时写一份 JSON")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print("找不到平台库：%s" % args.db)
        print("提示：设 PLATFORM_DATA_DIR 指向 agent-plugins/data/platform")
        return 2

    st = storemod.Store(args.db)
    try:
        s = st.stats_overview(days=args.days)
    finally:
        st.close()
    s["db"] = args.db
    print_report(s)
    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        print("已写入 %s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
