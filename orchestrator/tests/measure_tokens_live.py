# -*- coding: utf-8 -*-
"""token measured 四类云端实测（V1.1 §14 / 计划 P0-2b 收尾项）。

做法：复用 orchestrator.tests.measure_tokens 的四类代表性样本构造，
把同一份 messages/tools 通过 orchestrator.llm.chat 发云端（DeepSeek 官方端点），
读 usage.prompt_tokens 回填 measured，并计算 measured/estimated ratio。

类目（与 token-calibration-20261125.json 的 categories 一一对应）：
  a_decision_prompt_tools   chat(msgs, tools) 差分：带/不带 tools 两次，差值=tools 开销
  b_sql_generation_prompt   2 表 SQL prompt 作为单条 user message（契约档与 live 档各测）
  c_summary_prompt          summary_messages（20 行结果 JSON）
  d_conversation_window     build_window 后叠加 history 的决策请求

云端调用共 ~8 次、max_tokens=1，费用可忽略。不落盘密钥。

用法：
    python -m orchestrator.tests.measure_tokens_live --json results/runs/token-measured-20261126.json
"""
import argparse
import io
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from orchestrator import router, tokens                       # noqa: E402
from orchestrator.llm import chat as llm_chat                 # noqa: E402
from orchestrator.tests import measure_tokens as MT           # noqa: E402
from plugins.nl2s import prompt_builder as pb                 # noqa: E402


def _usage(msgs, tools=None):
    r = llm_chat(msgs, tools=tools, max_tokens=1, temperature=0)
    u = r.get("usage") or {}
    return {"prompt_tokens": int(u.get("prompt_tokens") or 0),
            "completion_tokens": int(u.get("completion_tokens") or 0),
            "total_tokens": int(u.get("total_tokens") or 0),
            "model": r.get("model"), "elapsed_ms": r.get("elapsed_ms")}


def measure_a():
    """决策 prompt + tools：带/不带 tools 差分（tools 开销单独可见）。"""
    manifests = MT.visible_manifests()
    tools, info = router.build_tools(manifests)
    msgs = router.decision_messages(MT.DECISION_QUERY, manifests, tools,
                                    available_dbs=[MT.DB, "demo_aftersale"])
    with_t = _usage(msgs, tools=tools)
    without_t = _usage(msgs)
    est = with_t.get("prompt_tokens") and None  # placeholder
    entry = MT.measure_decision_prompt()
    tools_measured = max(0, with_t["prompt_tokens"] - without_t["prompt_tokens"])
    # 契约 §8：tools 预算 = 300 + 60*(n-2)，n 为模型可见插件数（e2s 已隐藏）
    n = len(manifests)
    contract_budget = 300 + 60 * (n - 2)
    return {
        "estimated": entry["estimated"],
        "measured_prompt_with_tools": with_t,
        "measured_prompt_without_tools": without_t,
        "measured_tools_tokens": tools_measured,
        "tools_estimated": tokens.estimate_json(tools),
        "ratio_with_vs_estimated": round(
            with_t["prompt_tokens"] / entry["estimated"], 3) if entry["estimated"] else None,
        "visible_plugins": n,
        "tools_budget_from_contract": contract_budget,
        "tools_within_budget": tools_measured <= contract_budget,
        "note": "契约预算公式是按 estimate 粗估定的（tokens.py 头注释：2026-11-24 "
                "实测 876 字符 est 313 / real 471），本次差值与彼时一致；"
                "是否上调预算属契约层拍板项，不是本脚本能改的",
    }


def measure_b():
    """SQL 生成 prompt：契约档（<2000 字符截断）与 live 档（6000）各测 2 表样本。"""
    contract = MT._sql_samples(MT.SQL_PROMPT_MAX_CHARS)[1]
    live = MT._sql_samples(pb.MAX_PROMPT_CHARS)[1]
    # _sql_samples 只回体积元数据，prompt 原文要在本地重拼（同参数同输入必同输出）；
    # pb 用模块级导入（函数内重复 import 会使 pb 变局部名，先引用即 UnboundLocalError）
    def _rebuild(max_chars):
        tables = MT.SQL_TABLES[:2]
        md = [(t, pb.read_table_md(MT.CATALOG_DIR, MT.DB, t)) for t in tables]
        prompt, meta = pb.build_prompt(MT.SQL_QUESTION, md,
                                       catalog_dir=MT.CATALOG_DIR, db=MT.DB,
                                       max_rows=100, max_chars=max_chars,
                                       join_hints=MT.JOIN_HINTS)
        return prompt
    out = {"estimated": MT.measure_sql_prompt()["estimated"], "samples": {}}
    for name, limit in (("contract_2000", MT.SQL_PROMPT_MAX_CHARS),
                        ("live_6000", pb.MAX_PROMPT_CHARS)):
        prompt = _rebuild(limit)
        msgs = [{"role": "user", "content": prompt}]
        u = _usage(msgs)
        out["samples"][name] = {"chars": len(prompt),
                                "measured": u,
                                "ratio_vs_estimated_2tab": round(
                                    u["prompt_tokens"]
                                    / MT.measure_sql_prompt()["estimated"], 3)}
    return out


def measure_c():
    entry = MT.measure_summary_prompt()
    cities = ["深圳", "广州", "上海", "北京", "杭州", "成都"]
    rows = MT._rows([cities[i % len(cities)] for i in range(20)],
                    [30 + (i * 7) % 41 for i in range(20)])
    envelope = {"ok": True, "plugin": "nl2s",
                "data": {"columns": ["city", "orders"], "rows": rows,
                         "row_count": len(rows),
                         "verify_summary": "结果覆盖全部城市，无截断、无维度缺失"},
                "meta": {"elapsed_ms": 1830, "stages": {"sql_review": "规则预检通过"}},
                "error": None}
    msgs = router.summary_messages(MT.SUMMARY_QUERY, "nl2s", envelope)
    u = _usage(msgs)
    return {"estimated": entry["estimated"], "measured": u,
            "ratio": round(u["prompt_tokens"] / entry["estimated"], 3)
            if entry["estimated"] else None}


def measure_d():
    entry = MT.measure_conversation_window()
    messages = []
    for i, q in enumerate(MT.WINDOW_QUERIES):
        messages.append({"role": "user", "content": q})
        messages.append({
            "role": "assistant",
            "content": "共 8 行结果，%s（示例回答，用于校准窗口体积）" % q,
            "meta": {"envelope": {"ok": True, "data": {
                "columns": ["city", "orders"],
                "rows": MT._rows(["深圳", "广州", "上海", "北京", "杭州", "成都",
                                  "武汉", "西安"],
                                 [30 + i, 28 + i, 25 + i, 22 + i, 18 + i,
                                  15 + i, 9 + i, 7 + i]),
            }}}},
        )
    from platform_app import context as ctxmod
    win = ctxmod.build_window(messages, is_followup=True, anchor=MT.WINDOW_QUERIES[0])
    manifests = MT.visible_manifests()
    tools, _info = router.build_tools(manifests)
    msgs = router.decision_messages(MT.DECISION_QUERY, manifests, tools,
                                    history=win["history"], available_dbs=[MT.DB])
    u = _usage(msgs, tools=tools)
    return {"estimated_history_only": entry["estimated"],
            "estimated_decision_with_history": entry.get("decision_with_history_estimated"),
            "measured_decision_with_history": u,
            "ratio": round(u["prompt_tokens"]
                           / entry.get("decision_with_history_estimated"), 3)
            if entry.get("decision_with_history_estimated") else None}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=os.path.join(
        _ROOT, "results", "runs", "token-measured-20261126.json"))
    ap.add_argument("--skip", action="append", help="跳过某类（a/b/c/d）")
    args = ap.parse_args(argv)
    skip = set(args.skip or [])

    out = {"schema_version": 1, "date": "2026-11-26",
           "kind": "token-measured-cloud",
           "method": "orchestrator.llm.chat (DeepSeek 官方端点) usage.prompt_tokens",
           "note": "estimated 来自 token-calibration 同源样本；measured 为云端真实回传",
           "categories": {}}
    steps = [("a_decision_prompt_tools", measure_a), ("b_sql_generation_prompt", measure_b),
             ("c_summary_prompt", measure_c), ("d_conversation_window", measure_d)]
    for name, fn in steps:
        if name[0] in skip:
            out["categories"][name] = {"skipped": True}
            continue
        out["categories"][name] = fn()
        print("measured", name, flush=True)

    os.makedirs(os.path.dirname(args.json), exist_ok=True)
    with io.open(args.json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("written", args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
