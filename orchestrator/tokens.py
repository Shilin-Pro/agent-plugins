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
