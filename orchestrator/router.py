# -*- coding: utf-8 -*-
"""路由：manifest → OpenAI function-calling tools；主 LLM 决策；二次总结。

两跳预算（对应契约第 8 节）
--------------------------
hop1  decide()       : 只喂 manifest 摘要 + 用户指令，产出 {调哪个插件+参数} 或 {直接回答}
hop2  summarize()    : 只喂插件的 data（结果行），产出人话总结
      handle_failure(): 失败路径的 hop2，错误码/提示原样回传，模型选择「改参重试」或「告知用户」
中间没有任何第三次 LLM 调用。
"""
import json
import re

try:
    from . import llm, tokens, paths
except ImportError:  # 允许直接跑
    import llm  # type: ignore
    import tokens  # type: ignore
    import paths  # type: ignore


LLMError = llm.LLMError      # 绑定异常类：测试里 router.llm 会被替换，异常类不能跟着丢

TOOL_TOKEN_BUDGET = 300      # 契约：tools 定义总 token < 300
# 总结阶段从 data 里剥掉的键：这些不是"结果行"，带上只会污染总结/多烧 token
SUMMARY_STRIP_KEYS = ("sql", "generated_sql", "rewritten_sql", "query", "code",
                      "python", "history", "trace", "debug", "raw", "prompt")
SUMMARY_ROW_LIMIT = 50       # 总结阶段最多带多少行结果
SUMMARY_CHAR_LIMIT = 6000    # 结果 JSON 超过这个长度就截断行

_NATIVE_TOOLS = {"supported": None}   # None=未探测；False=已确认不支持，直接走 JSON 降级


# ---------------------------------------------------------------- tools 生成

# 从信息最全到最精简；一落进预算就停（保证不超预算，且优先保住信息量最大的字段）。
# 降级顺序按"丢掉后对选插件影响最小"排：先丢 when_not_to_use，再压 when_to_use，最后压摘要。
TIERS = (
    ("full", dict(with_not=True, desc_limit=40, summary_limit=60)),
    ("no_not", dict(with_not=False, desc_limit=40, summary_limit=60)),
    ("short_when", dict(with_not=False, desc_limit=20, summary_limit=40)),
    ("params_only", dict(with_not=False, desc_limit=20, summary_limit=30,
                         params_only=True)),
    ("name_only", dict(with_not=False, desc_limit=0, summary_limit=0,
                       params_only=True)),
)
TIER_NAMES = tuple(t[0] for t in TIERS)


def _one_line(s, limit=120):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s[:limit]


def _param_schema(spec):
    t = spec.get("type", "string")
    d = {"type": t if t in ("string", "integer", "number", "boolean") else "string",
         "description": _one_line(spec.get("desc", ""), 40)}
    if "default" in spec:
        d["default"] = spec["default"]
    if isinstance(spec.get("enum"), list):
        d["enum"] = spec["enum"][:8]
    return d


def _tool_from_manifest(m, with_not=True, desc_limit=100, summary_limit=60):
    """把一份 manifest 压成一个 OpenAI tool。不放 examples（省 token）。"""
    parts = [_one_line(m.get("summary"), summary_limit)]
    if m.get("when_to_use"):
        parts.append("用：" + _one_line(m["when_to_use"], desc_limit))
    if with_not and m.get("when_not_to_use"):
        parts.append("不用：" + _one_line(m["when_not_to_use"], desc_limit))
    params = m.get("params") or {}
    return {
        "type": "function",
        "function": {
            "name": m["name"],
            "description": " ".join(p for p in parts if p)[:240],
            "parameters": {
                "type": "object",
                "properties": {k: _param_schema(v if isinstance(v, dict) else {})
                               for k, v in params.items()},
                "required": [k for k, v in params.items()
                             if isinstance(v, dict) and v.get("required")],
            },
        },
    }


def build_tools(manifests, budget=TOOL_TOKEN_BUDGET):
    """manifest 摘要 → OpenAI tools。总 token 超预算时分级瘦身。

    返回 (tools, info)。info 记录瘦身档位与估算 token，便于审计。
    """
    names = sorted(manifests)
    tiers = TIERS
    chosen, est = None, None
    for tier_name, kw in tiers:
        kw = dict(kw)          # TIERS 是模块级常量，不能就地 pop
        summary_limit = kw.pop("summary_limit", 60)
        params_only = kw.pop("params_only", False)
        tools = []
        for n in names:
            m = manifests[n]
            if params_only:
                desc = _one_line(m.get("summary"), summary_limit) if summary_limit else ""
                tools.append({
                    "type": "function",
                    "function": {
                        "name": m["name"],
                        "description": desc,
                        "parameters": {
                            "type": "object",
                            "properties": {k: {"type": (v or {}).get("type", "string"),
                                               "description": _one_line((v or {}).get("desc", ""), 24)}
                                           if summary_limit else {"type": (v or {}).get("type", "string")}
                                           for k, v in (m.get("params") or {}).items()},
                            "required": [k for k, v in (m.get("params") or {}).items()
                                         if isinstance(v, dict) and v.get("required")],
                        },
                    },
                })
            else:
                tools.append(_tool_from_manifest(m, **kw))   # with_not / desc_limit
        est = tokens.estimate_json(tools)
        chosen = (tier_name, tools, est)
        if est <= budget:
            break
    tier_name, tools, est = chosen
    return tools, {"tier": tier_name, "est_tokens": est, "budget": budget,
                   "within_budget": est <= budget, "plugins": names,
                   "tool_chars": len(json.dumps(tools, ensure_ascii=False))}


# ---------------------------------------------------------------- prompts

DECISION_SYSTEM = """你是调度器。你只有插件，没有数据源。
规则：
1. 用户要取数、要统计、要导入表格 → 调对应插件；参数放用户原话，不要改写。
2. 闲聊、问你能做什么、问概念 → 不调插件，直接用中文简短回答。
3. 拿不准就不调插件，说明需要什么信息。
4. 每次最多调一个插件。
5. 用户话里出现的「XX库」「数据库 XX」或形如库名的标识（下划线连接的英文串），
   是 db 参数的值，不是文件名。这类词出现时说明用户已知库名，
   应直接把 db 填成它，不要反问用户要文件路径。
6. 只有当用户确实要给文件才需要 path；问数据不需要文件。"""


def decision_messages(query, manifests, tools, history=None):
    """hop1 的 messages。只含 manifest 摘要 + 用户指令 + 可选历史，不含任何表结构。

    history 只放最近几轮，且已经过 platform 层瘦身（每轮最多几行数据），
    避免把大结果集塞进决策 prompt。
    """
    lines = ["可用插件："]
    for n in sorted(manifests):
        m = manifests[n]
        lines.append("- %s：%s" % (n, _one_line(m.get("summary"), 60)))
        if m.get("when_to_use"):
            lines.append("  何时用：%s" % _one_line(m["when_to_use"], 60))
        ps = []
        for k, v in (m.get("params") or {}).items():
            v = v if isinstance(v, dict) else {}
            ps.append("%s(%s%s)" % (k, v.get("type", "string"),
                                    ",必填" if v.get("required") else ""))
        if ps:
            lines.append("  参数：%s" % "、".join(ps))
        # 把 manifest 里声明的可选值直接摊平，模型才不会瞎填中文名
        opts = m.get("options") or m.get("choices")
        if opts:
            lines.append("  可选值：%s" % _one_line("、".join(map(str, opts)), 200))
    lines.append("")
    lines.append("工作目录（相对路径按此解析）：%s" % paths.PROJECT_ROOT)
    lines.append("用户指令：%s" % query)

    msgs = [{"role": "system", "content": DECISION_SYSTEM}]
    # 历史放中间：system 之后、当前指令之前，模型能顺着上文理解追问
    for h in (history or []):
        role = h.get("role")
        if role not in ("user", "assistant"):
            continue
        c = (h.get("content") or "").strip()
        if c:
            msgs.append({"role": role, "content": c})
    msgs.append({"role": "user", "content": "\n".join(lines)})
    return msgs


SUMMARY_SYSTEM = """你是数据助手，负责把插件返回的结果讲清楚。
规则：
1. 只依据给出的数据回答，不要编造数字、不要补不存在的字段。
2. 先给结论，再给关键数字；结果多时只讲要点，并说明返回了多少行。
3. 不要重写 SQL，不要输出大段原始 JSON。
4. 中文、简短、可用 Markdown 表格。"""


FAIL_SYSTEM = """你是调度器，插件调用失败了，你要决定下一步。
只输出一个 JSON，不要解释：
{"action":"answer","answer":"给用户的中文回答"}
或
{"action":"retry","params":{改好的参数}}
判断依据：错误提示里明确说了该怎么改参数才 retry，否则 answer 并向用户说明。"""


def summary_messages(query, plugin, envelope, history=None):
    """hop2 的 messages：喂插件 data + 可选历史。不喂源码。

    为什么要 history：用户可能问「这个数据说明什么」，
    模型需要知道上下文才能答得准。
    """
    meta = envelope.get("meta") or {}
    body = {"plugin": plugin,
            "elapsed_ms": meta.get("elapsed_ms"),
            "data": _shrink(envelope.get("data"))}
    msgs = [{"role": "system", "content": SUMMARY_SYSTEM}]
    for h in (history or []):
        role = h.get("role")
        if role not in ("user", "assistant"):
            continue
        c = (h.get("content") or "").strip()
        if c:
            msgs.append({"role": role, "content": c})
    msgs.append({"role": "user",
                 "content": "用户指令：%s\n\n插件结果（JSON）：\n%s"
                 % (query, json.dumps(body, ensure_ascii=False, default=str))})
    return msgs


def failure_messages(query, plugin, params, envelope):
    """失败路径的 hop2：error.code / message / hint 原样给模型。"""
    err = envelope.get("error") or {}
    body = {"plugin": plugin, "params_tried": params,
            "error": {"code": err.get("code"),
                      "message": err.get("message"),
                      "hint": err.get("hint")}}
    return [{"role": "system", "content": FAIL_SYSTEM},
            {"role": "user", "content": "用户指令：%s\n\n失败信息（JSON）：\n%s"
             % (query, json.dumps(body, ensure_ascii=False, default=str))}]


def _shrink(data, row_limit=SUMMARY_ROW_LIMIT, char_limit=SUMMARY_CHAR_LIMIT):
    """结果集瘦身：行数上限 + 字符上限，避免把大对象喂回模型。"""
    if not isinstance(data, dict):
        return data
    out = {k: v for k, v in data.items()
           if k.lower() not in SUMMARY_STRIP_KEYS}
    if len(out) != len(data):
        out["_stripped_keys"] = sorted(set(data) - set(out))
    for key in ("rows", "records", "result", "data"):
        v = out.get(key)
        if isinstance(v, list) and len(v) > row_limit:
            out[key] = v[:row_limit]
            out["_rows_dropped"] = len(v) - row_limit
    s = json.dumps(out, ensure_ascii=False, default=str)
    if len(s) > char_limit:
        for key in ("rows", "records", "result", "data"):
            v = out.get(key)
            if isinstance(v, list) and len(v) > 5:
                keep = 5
                out[key] = v[:keep]
                out["_rows_dropped"] = len(v) - keep
                s = json.dumps(out, ensure_ascii=False, default=str)
                if len(s) <= char_limit:
                    break
        out["_truncated_chars"] = len(s)
    return out


# ---------------------------------------------------------------- 决策

class Decision(object):
    """hop1 的结果。action = 'call' | 'answer'。"""

    def __init__(self):
        self.action = "answer"
        self.plugin = None
        self.params = {}
        self.answer = ""
        self.reason = ""
        self.hop = ""            # function_call / json / none
        self.elapsed_ms = 0
        self.llm_ms = 0          # 纯模型耗时（不含本地解析）
        self.prompt_chars = 0
        self.usage = {}
        self.problems = []

    def to_dict(self):
        return {"action": self.action, "plugin": self.plugin, "params": self.params,
                "answer": self.answer, "reason": self.reason, "hop": self.hop,
                "llm_ms": self.llm_ms, "prompt_chars": self.prompt_chars,
                "usage": self.usage, "problems": self.problems}


def _extract_json(text):
    """从模型输出里挖第一段平衡的 JSON 对象。"""
    if not text:
        return None
    s = text.strip()
    s = re.sub(r"^\s*```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```\s*$", "", s)
    start = s.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(s[start:i + 1])
                    except json.JSONDecodeError:
                        break
        start = s.find("{", start + 1)
    return None


def _coerce_params(manifest, raw):
    """按 manifest 校验/瘦身参数。不调 LLM，纯本地规则。"""
    spec = manifest.get("params") or {}
    problems = []
    if not isinstance(raw, dict):
        return {}, ["模型给出的 params 不是对象"]
    out = {}
    for k, v in raw.items():
        if k not in spec:
            problems.append("忽略未知参数 %s" % k)
            continue
        s = spec[k] if isinstance(spec[k], dict) else {}
        t = s.get("type", "string")
        if v is None:
            continue
        if t == "integer":
            try:
                v = int(v)
            except (TypeError, ValueError):
                problems.append("参数 %s 需要整数，收到 %r" % (k, v))
                continue
        elif t == "number":
            try:
                v = float(v)
            except (TypeError, ValueError):
                problems.append("参数 %s 需要数字，收到 %r" % (k, v))
                continue
        elif t == "string" and not isinstance(v, str):
            v = str(v)
        elif t == "boolean" and not isinstance(v, bool):
            v = str(v).lower() in ("1", "true", "yes")
        out[k] = v
    for k, s in spec.items():
        s = s if isinstance(s, dict) else {}
        if s.get("required") and k not in out:
            if "default" in s:
                out[k] = s["default"]
            else:
                problems.append("缺少必填参数 %s" % k)
    return out, problems


def _apply_tool_calls(d, msg, manifests):
    """处理原生 tool_calls。"""
    calls = msg.get("tool_calls") or []
    if not calls:
        return False
    first = calls[0] or {}
    fn = first.get("function") or {}
    name = fn.get("name")
    args = fn.get("arguments")
    if name not in manifests:
        d.action = "answer"
        d.plugin = name
        d.reason = "模型选择了未知插件 %r" % name
        d.answer = ""
        return True
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except json.JSONDecodeError:
            args = {}
            d.problems.append("tool_calls.arguments 不是合法 JSON")
    params, problems = _coerce_params(manifests[name], args or {})
    d.action = "call"
    d.plugin = name
    d.params = params
    d.problems.extend(problems)
    d.reason = "模型选择插件 %s" % name
    return True


def _apply_json_decision(d, obj, manifests):
    """处理降级模式（模型输出一段 JSON）。"""
    action = str(obj.get("action") or obj.get("tool") or "").strip().lower()
    if action in ("call", "tool", "plugin") or obj.get("plugin") in manifests:
        name = obj.get("plugin") or obj.get("name") or obj.get("tool")
        if isinstance(name, dict):
            name = name.get("name")
        if name not in manifests:
            d.action = "answer"
            d.answer = str(obj.get("answer") or "")
            d.reason = "模型选择了未知插件 %r" % name
            return
        params, problems = _coerce_params(manifests[name], obj.get("params") or {})
        d.action = "call"
        d.plugin = name
        d.params = params
        d.problems.extend(problems)
        d.reason = str(obj.get("reason") or "模型选择插件 %s" % name)
        return
    d.action = "answer"
    d.answer = str(obj.get("answer") or obj.get("content") or "").strip()
    d.reason = str(obj.get("reason") or "模型判断无需插件")


def _json_fallback(query, manifests, tools):
    """降级：不用 tools，让模型输出一段 JSON 决策。"""
    compact = json.dumps([{"name": n,
                           "summary": _one_line(m.get("summary"), 40),
                           "when": _one_line(m.get("when_to_use"), 40),
                           "params": {k: ((v or {}).get("desc") or "")[:30]
                                      for k, v in (m.get("params") or {}).items()}}
                          for n, m in sorted(manifests.items())], ensure_ascii=False)
    msgs = [{"role": "system", "content":
             "你是调度器。根据用户指令在插件里选一个，或选择不调。只输出一个 JSON，不要解释。\n"
             "格式：{\"action\":\"call\",\"plugin\":\"<名称>\",\"params\":{...},\"reason\":\"...\"}\n"
             "或：{\"action\":\"answer\",\"answer\":\"给用户的中文回答\"}\n"
             "可用插件：\n" + compact},
            {"role": "user", "content": query}]
    r = llm.chat(msgs, tools=None, timeout=60, max_tokens=600)
    return r, msgs


def decide(query, manifests, tools=None, prefer_native=True, history=None):
    """hop1：主 LLM 决策。返回 Decision。

    优先原生 function calling；服务端明确不支持时自动降级为 JSON 决策，并记在 decision.hop。

    history: 最近几轮对话。追问「那广州呢」必须靠它才知道"那"指什么。
    """
    d = Decision()
    tools = tools if tools is not None else build_tools(manifests)[0]
    msgs = decision_messages(query, manifests, tools, history=history)
    d.prompt_chars = llm._prompt_chars(msgs)

    use_native = prefer_native and _NATIVE_TOOLS["supported"] is not False
    if use_native and not tools:
        use_native = False

    if use_native:
        try:
            r = llm.chat(msgs, tools=tools, tool_choice="auto", timeout=60, max_tokens=800)
            d.hop = "function_call"
            d.llm_ms = r["elapsed_ms"]
            d.usage = r["usage"]
            msg = r["message"]
            if _apply_tool_calls(d, msg, manifests):
                _NATIVE_TOOLS["supported"] = True
                return d
            # 200 但没有 tool_calls：可能模型直接回答，也可能把 JSON 写进 content
            content = (msg.get("content") or "").strip()
            obj = _extract_json(content)
            if isinstance(obj, dict) and (obj.get("action") or obj.get("plugin")):
                _apply_json_decision(d, obj, manifests)
                d.hop = "function_call+json"
                _NATIVE_TOOLS["supported"] = True
                return d
            _NATIVE_TOOLS["supported"] = True
            d.action = "answer"
            d.answer = content
            d.reason = "模型直接回答（未调用工具）"
            return d
        except LLMError as e:
            if e.status in (400, 404, 422, 405) or "tool" in (e.body or "").lower():
                llm.warn("服务端不支持 function calling（HTTP %s），降级为 JSON 决策" % e.status)
                _NATIVE_TOOLS["supported"] = False
            else:
                raise

    # 降级路径
    r, msgs = _json_fallback(query, manifests, tools)
    d.hop = "json"
    d.llm_ms = r["elapsed_ms"]
    d.usage = r["usage"]
    d.prompt_chars = llm._prompt_chars(msgs)
    obj = _extract_json(r["message"].get("content") or "")
    if not isinstance(obj, dict):
        d.action = "answer"
        d.answer = (r["message"].get("content") or "").strip()
        d.reason = "降级模式：模型没有输出合法 JSON，按原文回答"
        return d
    _apply_json_decision(d, obj, manifests)
    return d


# ---------------------------------------------------------------- hop2

def summarize(query, plugin, envelope, timeout=90, history=None):
    """hop2：拿插件 data 做总结/分析。返回 (text, info)。"""
    msgs = summary_messages(query, plugin, envelope, history=history)
    r = llm.text(msgs, timeout=timeout)
    return r["text"], {"llm_ms": r["elapsed_ms"], "via": r["via"],
                       "prompt_chars": r["prompt_chars"], "usage": r["usage"]}


def handle_failure(query, plugin, params, envelope, timeout=90):
    """失败路径的 hop2：错误码/提示原样回传，模型选 retry 或 answer。

    返回 {"action":"retry"|"answer", "params":{}, "answer":"", "llm_ms", "prompt_chars"}。
    """
    msgs = failure_messages(query, plugin, params, envelope)
    r = llm.text(msgs, timeout=timeout)
    obj = _extract_json(r["text"]) or {}
    out = {"action": "answer", "params": {}, "answer": r["text"].strip(),
           "llm_ms": r["elapsed_ms"], "via": r["via"],
           "prompt_chars": r["prompt_chars"], "usage": r["usage"]}
    if str(obj.get("action")).lower() == "retry" and isinstance(obj.get("params"), dict):
        out["action"] = "retry"
        out["params"] = obj["params"]
        out["answer"] = str(obj.get("reason") or "")
    elif obj.get("action") == "answer":
        out["answer"] = str(obj.get("answer") or r["text"]).strip()
    return out


def rule_summary(query, plugin, envelope):
    """无 LLM 的兜底拼装：重试路径用它做最终总结，保证 LLM 总调用数 ≤ 2。"""
    meta = envelope.get("meta") or {}
    if not envelope.get("ok"):
        err = envelope.get("error") or {}
        return "插件 %s 执行失败：%s（%s）。%s" % (
            plugin, err.get("message"), err.get("code"), err.get("hint") or "")
    data = envelope.get("data") or {}
    lines = ["插件 %s 执行成功，耗时 %s ms。" % (plugin, meta.get("elapsed_ms"))]
    if isinstance(data, dict):
        for k, v in data.items():
            if k.startswith("_"):
                continue
            if isinstance(v, list):
                lines.append("- %s：%d 行" % (k, len(v)))
            elif isinstance(v, (str, int, float)) and not isinstance(v, bool):
                lines.append("- %s：%s" % (k, v))
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    sys.path.insert(0, paths.ORCH_DIR)
    import registry  # type: ignore
    ms, bad = registry.load()
    tl, info = build_tools(ms)
    print(json.dumps({"tools_info": info, "tools": tl,
                      "prompt_est_tokens": tokens.estimate_json(decision_messages("x", ms, tl))},
                     ensure_ascii=False, indent=2))
