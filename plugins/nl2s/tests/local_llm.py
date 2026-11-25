# -*- coding: utf-8 -*-
"""评测脚本共享的「本地 Ollama / 云端 API」双通道开关。

为什么集中在这里（2026-11-24）：此前每个评测脚本各写一份 --local，
参数名/默认值/think 开关各有差异，云端 402 时有的能跑有的不能。
统一后所有 eval_* 的 --local 行为一致：同一个模型、同一个 think:false、
同一个提示词预算口径，结果才可横向对比。

用法（评测脚本 main 里）：
    from plugins.nl2s.tests.local_llm import add_local_args, patch_local

    args = add_local_args(ap).parse_args(argv)   # 加 --local/--local-model/--local-base
    patch_local(args, nl2s_plugin_module)        # 需要 generate_sql 的脚本
    # 若脚本还调主表仲裁（primary_arbiter）：
    patch_local(args, primary_arbiter_module.dbmod)

注意：patch 的是模块属性（P.generate_sql / A.dbmod.call_llm），
不是全局 urllib——其他插件的调用不受影响。
"""
import json
import os
import urllib.request


def add_local_args(ap):
    """给 ArgumentParser 加三个统一参数，返回原 ap（链式 .parse_args）。"""
    ap.add_argument("--local", action="store_true",
                    help="走本地 Ollama（云端 402 时的替代通道）；"
                         "结果不可与云端模型直接对比，报告须标注")
    ap.add_argument("--local-model",
                    default=os.environ.get("NL2S_LOCAL_MODEL", "qwen3.5:4b-4k"))
    ap.add_argument("--local-base",
                    default=os.environ.get("NL2S_LOCAL_BASE", "http://127.0.0.1:11434"))
    return ap


def local_generate_sql(prompt, model=None, base=None, num_predict=160):
    """本地 SQL 生成：Ollama /api/chat，think:false（qwen3.5 必需）。"""
    model = model or os.environ.get("NL2S_LOCAL_MODEL", "qwen3.5:4b-4k")
    base = base or os.environ.get("NL2S_LOCAL_BASE", "http://127.0.0.1:11434")
    payload = {"model": model, "stream": False, "think": False,
               "messages": [{"role": "user", "content": prompt}],
               "options": {"temperature": 0, "num_predict": num_predict}}
    req = urllib.request.Request(
        base.rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=180) as r:
        out = json.loads(r.read().decode())
    return (out.get("message") or {}).get("content") or ""


def local_call_llm(messages, timeout=None, model=None, base=None, **kw):
    """本地仲裁 LLM：签名对齐 dbmod.call_llm（msgs, timeout）。"""
    model = model or os.environ.get("NL2S_LOCAL_MODEL", "qwen3.5:4b-4k")
    base = base or os.environ.get("NL2S_LOCAL_BASE", "http://127.0.0.1:11434")
    payload = {"model": model, "stream": False, "think": False,
               "messages": list(messages or []),
               "options": {"temperature": 0, "num_predict": 160}}
    req = urllib.request.Request(
        base.rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=int(timeout or 120)) as r:
        out = json.loads(r.read().decode())
    return (out.get("message") or {}).get("content") or ""


def patch_local(args, module, which="generate_sql"):
    """把 module.<which> 替换成本地实现（仅当 args.local 为真）。

    which="generate_sql" → module 是 nl2s.plugin
    which="call_llm"     → module 是 primary_arbiter.dbmod（或任意 db 模块）
    """
    if not getattr(args, "local", False):
        return False
    model = args.local_model
    base = args.local_base
    if which == "generate_sql":
        setattr(module, which,
                lambda prompt, _m=model, _b=base: local_generate_sql(prompt, _m, _b))
    elif which == "call_llm":
        setattr(module, which,
                lambda msgs, timeout=None, _m=model, _b=base, **kw:
                local_call_llm(msgs, timeout, _m, _b))
    else:
        raise ValueError("unknown patch target: %s" % which)
    return True


def describe(args):
    """返回给报告用的 LLM 说明（写进 summary.llm）。"""
    if not getattr(args, "local", False):
        return "cloud:deepseek-flash"
    return "local:%s" % args.local_model
