# -*- coding: utf-8 -*-
"""LLM 接入层：orchestrator 里唯一发 HTTP 请求的模块。

设计要点
--------
1. 配置全部复用 excel2mysql 的 core.LLM_CONFIG（同一份 .env、同一个 base/model/key），
   本模块不解析密钥、不打印密钥、不落盘密钥。
2. 决策跳需要 OpenAI function calling（tools 字段），而 core._call_llm(messages)
   只发 messages 并返回 content 文本 —— 没有 tools 通道。所以：
     - 决策跳：本模块自己发 /chat/completions（带 tools）；
     - 降级决策：core._call_llm 输出一段 JSON（服务端不支持 tools 时走这里）；
     - 总结跳：纯文本，直接复用 core._call_llm（已在 excel2mysql 里长期使用）。
3. 确定性参数与 core 保持一致：temperature=0 / top_p=1 / top_k=1 / seed 固定，
   服务端不接受时自动去掉重试（与 core 的处理方式一致）。
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

try:
    from . import paths
except ImportError:  # 允许 python orchestrator/llm.py 直接跑
    import paths  # type: ignore


DEFAULT_BASE = "https://api.siliconflow.cn/v1"
DEFAULT_MODEL = "deepseek-ai/DeepSeek-V3"
DEFAULT_TIMEOUT = 120

_KEY_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{6,})")
_BEARER_RE = re.compile(r"(Bearer\s+)\S+")


def redact(text):
    """任何要进日志/报错的文本先过这里，避免密钥外泄。"""
    s = str(text)
    s = _KEY_RE.sub("sk-***", s)
    s = _BEARER_RE.sub(r"\1***", s)
    return s


def warn(msg):
    sys.stderr.write("[orchestrator.llm] " + redact(msg) + "\n")
    sys.stderr.flush()


class LLMError(RuntimeError):
    """HTTP/网络层失败。status 为 None 表示网络错误；400/422 常用于判断 tools 不支持。"""

    def __init__(self, message, status=None, body=""):
        super().__init__(redact(message))
        self.status = status
        self.body = redact(body)[:400]


# ---------------------------------------------------------------- 配置

_CFG = None
_CORE = None
_CORE_TRIED = False


def _core():
    """尝试拿到 excel2mysql 模块（复用 _call_llm 与 LLM_CONFIG）。"""
    global _CORE, _CORE_TRIED
    if _CORE_TRIED:
        return _CORE
    _CORE_TRIED = True
    try:
        if paths.E2M_DIR not in sys.path:
            sys.path.insert(0, paths.E2M_DIR)
        import excel2mysql as core  # noqa: F401
        _CORE = core
    except Exception as e:  # noqa: BLE001
        warn("无法 import excel2mysql（%s），改用 .env 直读" % type(e).__name__)
        _CORE = None
    return _CORE


def _read_dotenv(path):
    out = {}
    if not os.path.exists(path):
        return out
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                elif ":" in line:
                    k, v = line.split(":", 1)
                else:
                    continue
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    out[k] = v
    except Exception:  # noqa: BLE001
        pass
    return out


def config():
    """返回 {base, key, model, timeout, max_tokens, deterministic, seed, source}。

    优先 core.LLM_CONFIG；core 不可用时直读 .env（环境变量优先级最高）。
    """
    global _CFG
    if _CFG is not None:
        return _CFG

    core = _core()
    cfg = {}
    if core is not None:
        lc = getattr(core, "LLM_CONFIG", {}) or {}
        cfg = {
            "base": lc.get("api_base") or DEFAULT_BASE,
            "key": lc.get("api_key") or "",
            "model": lc.get("model") or DEFAULT_MODEL,
            "timeout": int(lc.get("timeout") or DEFAULT_TIMEOUT),
            "max_tokens": int(lc.get("max_tokens") or 4000),
            "deterministic": bool(lc.get("deterministic", True)),
            "seed": int(lc.get("seed") or 42),
            "temperature": float(lc.get("temperature") or 0.0),
            "source": "core.LLM_CONFIG",
        }

    if not cfg.get("key"):
        env = _read_dotenv(os.path.join(paths.E2M_DIR, ".env"))
        for k in ("LLM_API_KEY", "LLM_API_BASE", "LLM_MODEL", "LLM_TIMEOUT"):
            if os.environ.get(k):
                env[k] = os.environ[k]
        cfg = {
            "base": env.get("LLM_API_BASE") or DEFAULT_BASE,
            "key": env.get("LLM_API_KEY") or "",
            "model": env.get("LLM_MODEL") or DEFAULT_MODEL,
            "timeout": int(env.get("LLM_TIMEOUT") or DEFAULT_TIMEOUT),
            "max_tokens": 4000,
            "deterministic": True,
            "seed": 42,
            "temperature": 0.0,
            "source": ".env",
        }

    if not cfg["key"]:
        raise LLMError("未配置 LLM_API_KEY（检查 excel2mysql/.env）")

    # 环境变量最高优先，便于临时切模型
    for env_k, key in (("LLM_API_BASE", "base"), ("LLM_MODEL", "model")):
        if os.environ.get(env_k):
            cfg[key] = os.environ[env_k]
    if os.environ.get("LLM_API_KEY"):
        cfg["key"] = os.environ["LLM_API_KEY"]

    _CFG = cfg
    return _CFG


def config_summary():
    """可安全打印的配置摘要（无密钥）。"""
    c = config()
    return {"base": c["base"], "model": c["model"],
            "key_set": bool(c["key"]), "source": c["source"],
            "deterministic": c["deterministic"], "timeout": c["timeout"]}


# ---------------------------------------------------------------- HTTP

def _post(payload, timeout):
    cfg = config()
    url = cfg["base"].rstrip("/") + "/chat/completions"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Authorization": "Bearer " + cfg["key"],
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
        raise LLMError("HTTP %s %s" % (e.code, body[:200]), status=e.code, body=body)
    except urllib.error.URLError as e:
        raise LLMError("网络错误: %s" % e.reason)
    except json.JSONDecodeError as e:
        raise LLMError("返回不是合法 JSON: %s" % e)


def chat(messages, tools=None, tool_choice=None, timeout=None,
         max_tokens=None, temperature=None):
    """调 /chat/completions。

    返回 {"message": {...}, "usage": {...}, "elapsed_ms": int, "model": str}
    tools 不为空时带上 function calling 字段；服务端拒绝 tools 会抛 LLMError(status)。
    """
    cfg = config()
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "stream": False,
        "n": 1,
        "max_tokens": int(max_tokens or cfg["max_tokens"]),
        "temperature": cfg["temperature"] if temperature is None else temperature,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"
    if cfg["deterministic"]:
        payload.update({"top_p": 1, "top_k": 1,
                        "presence_penalty": 0, "frequency_penalty": 0,
                        "seed": cfg["seed"]})

    t0 = time.time()
    timeout = timeout or cfg["timeout"]
    try:
        data = _post(payload, timeout)
    except LLMError as e:
        # 与 core 一致：服务端不认 top_k/seed 就去掉重试一次
        if e.status in (400, 422) and ("top_k" in payload or "seed" in payload):
            warn("服务不接受确定性参数（%s），去掉 top_k/seed 重试" % (e.body or "")[:120])
            for k in ("top_k", "seed"):
                payload.pop(k, None)
            data = _post(payload, timeout)
        else:
            raise
    elapsed = int((time.time() - t0) * 1000)

    choices = data.get("choices") or []
    if not choices:
        raise LLMError("返回没有 choices: %s" % redact(json.dumps(data, ensure_ascii=False))[:300])
    return {"message": choices[0].get("message") or {},
            "usage": data.get("usage") or {},
            "elapsed_ms": elapsed,
            "model": data.get("model") or cfg["model"],
            "id": data.get("id"),
            "finish_reason": choices[0].get("finish_reason")}


def text(messages, timeout=None, via_core=True):
    """纯文本一跳：默认直接复用 excel2mysql 的 core._call_llm。

    返回 {"text", "elapsed_ms", "via", "usage", "prompt_chars"}。
    """
    t0 = time.time()
    core = _core() if via_core else None
    if core is not None:
        try:
            out = core._call_llm(messages, timeout=timeout)
            return {"text": (out or "").strip(),
                    "elapsed_ms": int((time.time() - t0) * 1000),
                    "via": "core._call_llm", "usage": {},
                    "prompt_chars": _prompt_chars(messages)}
        except Exception as e:  # noqa: BLE001
            warn("core._call_llm 失败（%s），回落到本模块 HTTP" % type(e).__name__)
    r = chat(messages, timeout=timeout)
    return {"text": (r["message"].get("content") or "").strip(),
            "elapsed_ms": r["elapsed_ms"],
            "via": "http", "usage": r["usage"],
            "prompt_chars": _prompt_chars(messages)}


def _prompt_chars(messages):
    return sum(len(str(m.get("content") or "")) for m in messages)


# ---------------------------------------------------------------- 自检

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(config_summary(), ensure_ascii=False, indent=2))
    r = text([{"role": "user", "content": "只回复两个字符：可用"}], timeout=30)
    print(json.dumps({"reply": r["text"], "elapsed_ms": r["elapsed_ms"], "via": r["via"]},
                     ensure_ascii=False))
