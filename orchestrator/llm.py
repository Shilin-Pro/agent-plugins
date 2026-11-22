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
3. 确定性参数：官方端点用 temperature=0（非思考模式），不发 top_k/seed；
   第三方兼容网关仍发 top_p/top_k/seed，服务端不接受时自动去掉重试。
   两套参数由 build_payload 按端点分流——见 is_deepseek 的说明。
"""
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse

try:
    from . import paths
except ImportError:  # 允许 python orchestrator/llm.py 直接跑
    import paths  # type: ignore


# 2026-11-21：真实 LLM 切到 DeepSeek 官方 API（deepseek-flash = V4.1 Flash）。
# 有 excel2mysql/.env 时以配置为准；这里只是"没配置时"的兜底默认值。
DEFAULT_BASE = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_TIMEOUT = 120

_KEY_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{6,})")
_BEARER_RE = re.compile(r"(Bearer\s+)\S+")


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


# 重试与熔断（审计 P2 #22 / C7）
# 以前 5xx/网络错误直接抛给用户，且每次新建 TLS 连接（多 200~500ms）。
RETRIES = max(0, _env_int("ORCH_LLM_RETRIES", 2))
BREAKER_THRESHOLD = max(1, _env_int("ORCH_LLM_BREAKER_THRESHOLD", 5))
BREAKER_WINDOW_S = max(10, _env_int("ORCH_LLM_BREAKER_WINDOW", 60))
BREAKER_HOLD_S = max(5, _env_int("ORCH_LLM_BREAKER_HOLD", 30))

# 熔断器优先用共享实例（excel2mysql/llm_breaker.py，CLOSED/OPEN/HALF_OPEN 三态）。
# 为什么必须共享：nl2s 的 SQL 生成、e2s 的类型推断都走 core._call_llm，
# 与本模块调的是同一个云端服务——熔断状态不互通的话，hop1 秒挂了，
# SQL 生成还在各自干等 60s 超时（审计 C7 的原始问题）。
# 共享模块加载失败时，用下面的进程内兜底（语义等价的旧实现）。
_BREAKER_MOD = None
_BREAKER_TRIED = False

# 本地兜底状态（仅当共享模块加载失败时使用）
_LOCAL_LOCK = threading.Lock()
_LOCAL = {"fails": [], "open_until": 0.0, "reason": "", "probing": False}


def _get_breaker_mod():
    global _BREAKER_MOD, _BREAKER_TRIED
    if _BREAKER_TRIED:
        return _BREAKER_MOD
    _BREAKER_TRIED = True
    try:
        if paths.E2M_DIR not in sys.path:
            sys.path.insert(0, paths.E2M_DIR)
        import llm_breaker
        _BREAKER_MOD = llm_breaker
    except Exception as e:  # noqa: BLE001
        warn("无法加载共享熔断器（%s），退化为进程内计数" % type(e).__name__)
        _BREAKER_MOD = None
    return _BREAKER_MOD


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
            "enable_thinking": bool(lc.get("enable_thinking")),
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
            "enable_thinking": (env.get("LLM_ENABLE_THINKING") or "0")
                               not in ("0", "false", "False", "no"),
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

# 线程内复用一个连接。以前每次 urlopen 都新建 TLS 会话，
# 一次决策 + 一次总结就多花 400~1000ms；常驻服务里这个开销是纯浪费。
# 用 thread-local 而不是全局锁：不同请求线程互不阻塞。
_TLS = threading.local()


def _close_conn():
    conn = getattr(_TLS, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    _TLS.conn = None
    _TLS.key = None


def _conn_for(url, timeout):
    u = urllib.parse.urlsplit(url)
    key = (u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80))
    conn = getattr(_TLS, "conn", None)
    if conn is not None and getattr(_TLS, "key", None) == key:
        conn.timeout = timeout
        return conn, u
    _close_conn()
    if key[0] == "https":
        conn = http.client.HTTPSConnection(key[1], key[2], timeout=timeout)
    else:
        conn = http.client.HTTPConnection(key[1], key[2], timeout=timeout)
    _TLS.conn = conn
    _TLS.key = key
    return conn, u


def _breaker_state():
    """调用前检查。返回 (open, wait_s, reason, probe_state)。

    probe_state 为 "half_open" 表示本次调用是半开探测——它成功/失败的
    记账方式与普通调用不同（成功直接闭合，失败立刻重新熔断），
    所以必须一路传给 _record_ok/_record_fail。
    """
    mod = _get_breaker_mod()
    if mod is not None:
        try:
            probe = mod.check()          # OPEN 时抛 BreakerOpen
            return False, 0, "", probe
        except mod.BreakerOpen as e:
            return True, e.wait_s, e.reason, None
    # ---- 本地兜底（共享模块不可用时）----
    with _LOCAL_LOCK:
        now = time.time()
        if _LOCAL["open_until"] > now:
            return True, int(_LOCAL["open_until"] - now) + 1, _LOCAL["reason"], None
        if _LOCAL["open_until"] > 0.0:
            # 冷却到期 → 半开：只放行一个探测，其余请求继续按 OPEN 拒绝
            if _LOCAL["probing"]:
                return True, 1, _LOCAL["reason"] + "（半开探测中）", None
            _LOCAL["probing"] = True
            return False, 0, "", "half_open"
        return False, 0, "", None          # 完全正常，不占用探测名额


def _record_fail(reason, probe_state=None):
    """记失败；窗口内到阈值就熔断一段时间，避免每个用户都等满超时。"""
    mod = _get_breaker_mod()
    if mod is not None:
        mod.fail(reason, probe_state=probe_state)
        return
    with _LOCAL_LOCK:
        now = time.time()
        if probe_state == "half_open":
            _LOCAL["open_until"] = now + BREAKER_HOLD_S
            _LOCAL["reason"] = reason[:160]
            _LOCAL["probing"] = False
            warn("半开探测失败，继续熔断 %ds：%s" % (BREAKER_HOLD_S, reason[:120]))
            return
        _LOCAL["fails"].append(now)
        while _LOCAL["fails"] and now - _LOCAL["fails"][0] > BREAKER_WINDOW_S:
            _LOCAL["fails"].pop(0)
        if len(_LOCAL["fails"]) >= BREAKER_THRESHOLD:
            _LOCAL["open_until"] = now + BREAKER_HOLD_S
            _LOCAL["reason"] = reason[:160]
            _LOCAL["fails"] = []
            _LOCAL["probing"] = False
            warn("LLM 连续失败 %d 次，熔断 %ds：%s"
                 % (BREAKER_THRESHOLD, BREAKER_HOLD_S, reason[:120]))


def _record_ok(probe_state=None):
    mod = _get_breaker_mod()
    if mod is not None:
        mod.ok(probe_state=probe_state)
        return
    with _LOCAL_LOCK:
        _LOCAL["fails"] = []
        _LOCAL["open_until"] = 0.0
        _LOCAL["reason"] = ""
        _LOCAL["probing"] = False


def breaker_status():
    """给 /api/health 和前端提示用的快照（无敏感信息）。"""
    mod = _get_breaker_mod()
    if mod is not None:
        st = mod.status()
    else:
        with _LOCAL_LOCK:
            now = time.time()
            open_ = _LOCAL["open_until"] > now
            st = {"name": "llm", "open": open_,
                  "wait_s": int(_LOCAL["open_until"] - now) + 1 if open_ else 0,
                  "reason": _LOCAL["reason"] if open_ else "",
                  "recent_failures": len(_LOCAL["fails"]),
                  "threshold": BREAKER_THRESHOLD,
                  "window_s": BREAKER_WINDOW_S,
                  "hold_s": BREAKER_HOLD_S,
                  "probing": _LOCAL["probing"]}
    st["backend"] = "shared" if mod is not None else "local"
    return st


def _post_once(payload, timeout):
    cfg = config()
    url = cfg["base"].rstrip("/") + "/chat/completions"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Authorization": "Bearer " + cfg["key"],
               "Content-Type": "application/json",
               "Accept": "application/json",
               "Connection": "keep-alive"}
    conn, u = _conn_for(url, timeout)
    path = u.path + (("?" + u.query) if u.query else "")
    try:
        conn.request("POST", path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
    except (http.client.HTTPException, OSError) as e:
        _close_conn()          # 连接坏了必须丢弃，否则下次还用它
        raise LLMError("网络错误: %s: %s" % (type(e).__name__, e))
    text = raw.decode("utf-8", "replace")
    if resp.status >= 400:
        raise LLMError("HTTP %s %s" % (resp.status, text[:200]),
                       status=resp.status, body=text)
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise LLMError("返回不是合法 JSON: %s" % e)


def _retryable(e):
    """4xx（除 408/429）是参数/鉴权问题，重试没有意义。"""
    if e.status is None:
        return True
    if e.status in (408, 429):
        return True
    return e.status >= 500


def _post(payload, timeout):
    open_, wait_s, reason, probe = _breaker_state()
    if open_:
        raise LLMError("LLM 服务熔断中（约 %ds 后重试）：%s" % (wait_s, reason))

    last = None
    for attempt in range(RETRIES + 1):
        try:
            data = _post_once(payload, timeout)
            _record_ok(probe)
            return data
        except LLMError as e:
            last = e
            if not _retryable(e) or attempt >= RETRIES:
                break
            backoff = min(4.0, 0.5 * (2 ** attempt))
            warn("LLM 请求失败（%s），%.1fs 后重试 %d/%d"
                 % (e, backoff, attempt + 1, RETRIES))
            time.sleep(backoff)
    _record_fail(str(last), probe_state=probe)
    raise last


def is_deepseek(base=None):
    """是否 DeepSeek 官方端点（api.deepseek.com）。

    官方接口和「OpenAI 兼容网关」的参数不是一回事：
      - 思考开关是 thinking.type，不是阿里的 enable_thinking；
      - 没有 top_k / seed；presence_penalty / frequency_penalty 已废弃；
      - deepseek-flash 非思考模式 top_p 恒为 1.0，传了也被忽略；
      - 思考模式下 temperature 不生效。
    和 excel2mysql.llm_payload 保持同一套判断，两边不能各写一套。
    """
    return "api.deepseek.com" in (base or config()["base"] or "")


def build_payload(messages, max_tokens=None, temperature=None,
                  tools=None, tool_choice=None):
    """按供应商拼 /chat/completions 请求体。"""
    c = config()
    thinking = bool(c.get("enable_thinking"))
    temp = c["temperature"] if temperature is None else temperature
    p = {"model": c["model"], "messages": messages, "stream": False,
         "max_tokens": int(max_tokens or c["max_tokens"])}

    if is_deepseek(c["base"]):
        p["thinking"] = {"type": "enabled" if thinking else "disabled"}
        if thinking:
            p["reasoning_effort"] = os.environ.get("LLM_REASONING_EFFORT") or "high"
            # 思考模式下 temperature 不生效，不发，避免让人误以为调了温
        else:
            p["temperature"] = 0 if c["deterministic"] else temp
    else:
        p["n"] = 1
        p["enable_thinking"] = thinking
        # 确定性模式必须贪婪解码：以前这里先写 temp=0.7、只在 deterministic
        # 分支补 top_k/seed（没覆盖 temperature），导致网关路径「配了确定性
        # 但仍在 0.7 采样」。core.llm_payload 一直是 temp=0，两边必须一致。
        p["temperature"] = 0 if c["deterministic"] else temp
        if c["deterministic"]:
            p.update({"top_p": 1, "top_k": 1, "presence_penalty": 0,
                      "frequency_penalty": 0, "seed": c["seed"]})

    if tools:
        p["tools"] = tools
        p["tool_choice"] = tool_choice or "auto"
    return p


def chat(messages, tools=None, tool_choice=None, timeout=None,
         max_tokens=None, temperature=None):
    """调 /chat/completions。

    返回 {"message": {...}, "usage": {...}, "elapsed_ms": int, "model": str}
    tools 不为空时带上 function calling 字段；服务端拒绝 tools 会抛 LLMError(status)。
    """
    cfg = config()
    payload = build_payload(messages, max_tokens=max_tokens,
                            temperature=temperature,
                            tools=tools, tool_choice=tool_choice)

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
