# -*- coding: utf-8 -*-
"""运营看板的口径：分布计数、分位延迟、token 累加、成本。

为什么要测这个
--------------
看板的数字会直接进周报和面试材料，口径错了比没有更糟：
- 分母不是"总轮次"，各分类占比加起来不等于 100%，看起来就假；
- 没配价格却算出 0 元，会被读成"不花钱"；
- P95 用错索引会算成 P75，SLA 承诺就虚了。

用固定数据验算，不连库不调模型。
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from platform_app.store import Store  # noqa: E402

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def main():
    root = tempfile.mkdtemp(prefix="selftest_")  # 不落仓库：中断也不污染工作区
    os.makedirs(root, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="stats_", dir=root)
    db = os.path.join(tmp, "p.db")
    saved = {k: os.environ.get(k) for k in ("LLM_PRICE_IN", "LLM_PRICE_OUT")}
    try:
        for k in saved:
            os.environ.pop(k, None)
        st = Store(db)
        now = time.time()

        # 4 条已知轨迹：延迟 100/200/300/400，路径 2 metric + 1 llm + 1 缓存
        rows = [
            ("metric", "ok", 100, 100, 50, 150),
            ("metric", "ok", 200, 100, 50, 150),
            ("llm", "ok", 300, 200, 100, 300),
            ("cache", "error", 400, 0, 0, 0),
        ]
        for i, (path, status, ms, pt, ct, tt) in enumerate(rows):
            st.add_turn_trace({
                "turn_id": "tr_test%d" % i, "session_id": "s1", "status": status,
                "sql_source": path, "plugin": "nl2s", "role": "analyst",
                "llm_hops": 0 if path == "cache" else 1,
                "elapsed_ms": ms, "prompt_tokens": pt, "completion_tokens": ct,
                "total_tokens": tt, "created_at": now - 60,
            })
        # 一条超出窗口的旧轨迹：不应被算进 7 天统计
        st.add_turn_trace({
            "turn_id": "tr_old", "session_id": "s1", "status": "ok",
            "sql_source": "metric", "plugin": "nl2s", "role": "analyst",
            "elapsed_ms": 9999, "total_tokens": 1000,
            "created_at": now - 30 * 86400,
        })

        s = st.stats_overview(days=7)
        check("只统计窗口内轨迹", s["turns"] == 4, s["turns"])
        check("路径分布计数正确",
              s["by_path"] == {"metric": 2, "llm": 1, "cache": 1}, s["by_path"])
        check("路径占比合计 100%",
              sum(s["by_path"].values()) == s["turns"])
        check("状态分布正确", s["by_status"].get("error") == 1, s["by_status"])
        check("跳数分桶正确", s["llm_hops"]["1"] == 3 and s["llm_hops"]["0"] == 1,
              s["llm_hops"])
        check("token 累加正确",
              (s["prompt_tokens"], s["completion_tokens"], s["total_tokens"])
              == (400, 200, 600),
              (s["prompt_tokens"], s["completion_tokens"], s["total_tokens"]))
        check("P50 正确", s["percentiles_ms"]["p50"] == 200, s["percentiles_ms"])
        check("P95 取到末端", s["percentiles_ms"]["p95"] == 400, s["percentiles_ms"])
        check("平均延迟正确", s["percentiles_ms"]["avg"] == 250, s["percentiles_ms"])
        check("未配价格时不编成本", s["est_cost_cny"] is None
              and s["price_configured"] is False, s["est_cost_cny"])

        # 配了价格才计算：400 prompt + 200 completion，
        # 单价 1 元/百万 与 2 元/百万 -> 0.0004 + 0.0004 = 0.0008
        os.environ["LLM_PRICE_IN"] = "1"
        os.environ["LLM_PRICE_OUT"] = "2"
        s2 = st.stats_overview(days=7)
        check("配价格后算出成本", s2["est_cost_cny"] == 0.0008, s2["est_cost_cny"])
        check("配价格后标记为已配置", s2["price_configured"] is True)

        # 价格写错不能算成 0 元
        os.environ["LLM_PRICE_IN"] = "abc"
        os.environ.pop("LLM_PRICE_OUT", None)
        s3 = st.stats_overview(days=7)
        check("价格非法时退回未配置", s3["est_cost_cny"] is None, s3["est_cost_cny"])

        # 30 天窗口应包含旧轨迹
        s4 = st.stats_overview(days=60)
        check("窗口放大后包含旧轨迹", s4["turns"] == 5, s4["turns"])
        check("旧轨迹的 9999ms 影响 P99 而非 P50",
              s4["percentiles_ms"]["p99"] == 9999 and s4["percentiles_ms"]["p50"] == 200,
              s4["percentiles_ms"])

        st.close()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-34s %s" % ("OK" if ok else "FAIL", name, detail))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
