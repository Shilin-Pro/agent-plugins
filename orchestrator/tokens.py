# -*- coding: utf-8 -*-
"""token 预算估算。

环境里没有 tiktoken，所以：
  - 线上守卫用 estimate()（按字符数 + 中日韩/ASCII 分档，偏保守、只用于卡预算）
  - 精确数字用 measure_tools_budget()：对同一句 user message 分别带/不带 tools
    各打一次 /chat/completions，用返回的 usage.prompt_tokens 相减，得到 tools 的
    真实 token 数（这是唯一可信的"实测"口径，不依赖本地分词器）。
"""
import json
import re

# 粗分档：CJK 字符约 1 token/字，ASCII 约 4 字符/token，JSON 标点偏贵（按 3.2 字符/token）
#
# ⚠️ 2026-11-24 云端实测：tools JSON 876 字符估算 313，真实 471（低估 34%）。
#    契约 §8 的预算公式（300+60*(n-2)）是按这个粗估定的，把系数改准会
#    直接让 3/4 插件超预算、契约测试变红——这是**契约层的设计决策**
#    （要不要提高预算/接受降档），不是估算函数能单方面改的。
#    实测数据存 results/runs/20261124-token-measurement.json，待拍板。
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")


def estimate(text):
    if not text:
        return 0
    s = str(text)
    cjk = len(_CJK.findall(s))
    ascii_ = len(s) - cjk
    return int(cjk * 1.0 + ascii_ / 3.2) + 1


def estimate_json(obj):
    return estimate(json.dumps(obj, ensure_ascii=False))


def measure_local(text_or_messages, model="qwen3.5:4b-4k",
                  base="http://127.0.0.1:11434", timeout=120):
    """用本地 Ollama 的真实 tokenizer 数 token（不依赖 tiktoken/云端 API）。

    Ollama /api/chat 响应带 prompt_eval_count = 真实输入 token 数。
    把待测文本作为一条 user message 发过去（num_predict=1 让模型只吐 1 个
    token），读 prompt_eval_count 就是这段文字的真实 token 数。

    注意：这是 **qwen3.5 的分词口径**，与 deepseek-flash 不完全一致
    （不同模型词表不同，中文差异通常 ±20%）。用途是"校准 estimate()
    的粗估偏差是否在可接受范围"，不是拿到云端的精确账单。

    返回 {"tokens", "model", "ok", "error"}。
    """
    import json as _json
    import urllib.request as _urllib

    if isinstance(text_or_messages, str):
        messages = [{"role": "user", "content": text_or_messages}]
    else:
        messages = list(text_or_messages or [])
    payload = {"model": model, "messages": messages, "stream": False,
               "think": False, "options": {"num_predict": 1}}
    req = _urllib.Request(
        base.rstrip("/") + "/api/chat",
        data=_json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _urllib.urlopen(req, timeout=timeout) as r:
            out = _json.loads(r.read().decode())
        return {"ok": True, "tokens": int(out.get("prompt_eval_count") or 0),
                "model": model,
                "cached": int(out.get("prompt_eval_cached_count") or 0)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:120])}


def measure_tools_budget(messages, tools, chat_fn=None):
    """实测 tools 字段的 token 开销。

    做法：同一个 messages，一次带 tools 一次不带，比较 usage.prompt_tokens。
    返回 {"tools_tokens", "prompt_tokens_with", "prompt_tokens_without", "ok"}。
    """
    if chat_fn is None:
        try:
            from .llm import chat as chat_fn  # type: ignore
        except ImportError:
            from llm import chat as chat_fn  # type: ignore
    tiny = [{"role": "user", "content": "ok"}]
    try:
        with_t = chat_fn(tiny, tools=tools, max_tokens=1, temperature=0)
        without_t = chat_fn(tiny, max_tokens=1, temperature=0)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    a = int((with_t.get("usage") or {}).get("prompt_tokens") or 0)
    b = int((without_t.get("usage") or {}).get("prompt_tokens") or 0)
    return {"ok": True, "tools_tokens": max(0, a - b),
            "prompt_tokens_with": a, "prompt_tokens_without": b,
            "estimate": estimate_json(tools)}


def calibrate(model="qwen3.5:4b-4k", base="http://127.0.0.1:11434"):
    """差分校准：测多段文本的 token 增量，排除 Ollama 固定开销。

    estimate() 用于预算守卫时需要知道"相对误差"，而单句测量的绝对值
    包含 Ollama 注入的模板 token（实测空 user message 约 12 token），
    短文本会被这项固定开销淹没。差分法：测 "ok" 和 "ok"+文本，相减。
    """
    import json as _json
    import urllib.request as _urllib

    def _count(text):
        payload = {"model": model,
                   "messages": [{"role": "user", "content": text}],
                   "stream": False, "think": False,
                   "options": {"num_predict": 1}}
        req = _urllib.Request(
            base.rstrip("/") + "/api/chat", data=_json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with _urllib.urlopen(req, timeout=120) as r:
            return int((_json.loads(r.read().decode())
                        .get("prompt_eval_count") or 0))

    baseline = _count("")           # Ollama 模板固定开销
    samples = ["ok", "一共有多少订单", "本月联想小新电脑买了多少台",
               "SELECT COUNT(*) FROM 04_fact_order WHERE order_time >= '2026-01-01'",
               "问题：本月联想小新电脑买了多少台？候选表：03_dim_product/04_fact_order"]
    out = {"model": model, "baseline_overhead": baseline, "rows": []}
    for s in samples:
        real = _count(s) - baseline   # 纯文本 token（扣掉模板开销）
        est = estimate(s)
        out["rows"].append({"text": s[:40], "estimate": est, "real": real,
                            "delta_pct": round(100.0 * (est - real) / max(1, real), 1)})
    return out


# ---------------------------------------------------------------- CLI 对照
if __name__ == "__main__":
    """估算 vs 真实 token 数对照。

    python -m orchestrator.tokens "中文问题一句话"
    python -m orchestrator.tokens --file prompt.txt
    python -m orchestrator.tokens --self        # 自检：几条固定文本
    python -m orchestrator.tokens --calibrate   # 差分校准（扣掉模板开销）
    """
    import os
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    argv = sys.argv[1:]
    if "--calibrate" in argv:
        print(json.dumps(calibrate(), ensure_ascii=False, indent=2))
        sys.exit(0)
    if not argv or "--self" in argv:
        samples = [
            "ok",
            "一共有多少订单",
            "本月联想小新电脑买了多少台",
            "SELECT COUNT(*) FROM 04_fact_order WHERE order_time >= '2026-01-01'",
            "问题：本月联想小新电脑买了多少台？候选表：03_dim_product/04_fact_order/05_fact_order_item",
        ]
    elif "--file" in argv:
        with open(argv[argv.index("--file") + 1], encoding="utf-8") as f:
            samples = [f.read()]
    else:
        samples = [" ".join(argv)]

    model = os.environ.get("NL2S_LOCAL_MODEL", "qwen3.5:4b-4k")
    print("模型: %s（真实 tokenizer = Ollama prompt_eval_count）" % model)
    print("%-8s %-8s %-8s %s" % ("估算", "真实", "偏差", "文本"))
    for s in samples:
        est = estimate(s)
        real = measure_local(s, model=model)
        if real.get("ok"):
            r = real["tokens"]
            print("%-8d %-8d %+7.1f%% %s" % (
                est, r, 100.0 * (est - r) / max(1, r), s[:50]))
        else:
            print("%-8d %-8s %-8s %s (错误: %s)" % (
                est, "-", "-", s[:50], real.get("error", "")[:40]))
