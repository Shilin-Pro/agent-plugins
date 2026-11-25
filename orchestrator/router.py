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
import os
import re
import time

try:
    from . import llm, tokens, paths
    from . import pii
except ImportError:  # 允许直接跑
    import llm  # type: ignore
    import tokens  # type: ignore
    import paths  # type: ignore
    import pii  # type: ignore


LLMError = llm.LLMError      # 绑定异常类：测试里 router.llm 会被替换，异常类不能跟着丢

TOOL_TOKEN_BUDGET = 300      # 契约 §8 基础预算：2 个插件时 300 token
# 每多 1 个插件加 60 token（4 插件 = 420）。单插件预算会随插件数增长，
# 但**不是无限**：预算上限 = 300 + 60*(n-2)，n<=2 时就是 300。
TOOL_BUDGET_PER_EXTRA_PLUGIN = 60


def token_budget(plugin_count):
    """按插件数算 tools token 预算（契约 §8，2026-11-21 修订）。

    2 插件 300；每多 1 个插件 +60。插件数 <=2 时仍是 300（不缩水）。
    """
    try:
        n = int(plugin_count)
    except (TypeError, ValueError):
        n = 2
    extra = max(0, n - 2)
    return TOOL_TOKEN_BUDGET + TOOL_BUDGET_PER_EXTRA_PLUGIN * extra


# 总结阶段从 data 里剥掉的键：这些不是"结果行"，带上只会污染总结/多烧 token
SUMMARY_STRIP_KEYS = ("sql", "generated_sql", "rewritten_sql", "query", "code",
                      "python", "history", "trace", "debug", "raw", "prompt",
                      # nl2s 诊断字段：喂给总结模型会被原样复述进回答正文
                      # （2026-11-19 用户截图实证：正文出现 rows/prompt_chars/gen_ms 全家桶）
                      "table_used", "join_hints", "columns", "row_count",
                      "repairs", "empty_repair", "prompt_chars", "select_ms",
                      "gen_ms", "fk_added", "adapted_rule", "faq_layer",
                      "faq_terms", "top_k",
                      # verify 的 issues 明细是给前端/调试的；结论由
                      # verify_summary（一句话人话）单独承载，不能一起剥掉
                      "verify")
SUMMARY_ROW_LIMIT = 50       # 总结阶段最多带多少行结果
SUMMARY_CHAR_LIMIT = 6000    # 结果 JSON 超过这个长度就截断行

# 原生 function calling 支持状态。
# 为什么要有 TTL：以前一次 400 就写死 False，进程不重启就永远走 JSON 降级
# （审计 P1 #12）。现在 10 分钟后自动重试原生，真的不支持再关。
try:
    NATIVE_TOOLS_TTL = max(60, int(os.environ.get("ORCH_NATIVE_TOOLS_TTL") or 600))
except (TypeError, ValueError):
    NATIVE_TOOLS_TTL = 600
_NATIVE_TOOLS = {"supported": None, "failed_at": 0.0}   # None=未探测/待重试


# ---------------------------------------------------------------- tools 生成

# 从信息最全到最精简；一落进预算就停（保证不超预算，且优先保住信息量最大的字段）。
# 降级顺序按"丢掉后对选插件影响最小"排：先丢 when_not_to_use，再压 when_to_use，最后压摘要。
TIERS = (
    ("full", dict(with_not=True, desc_limit=40, summary_limit=60)),
    ("no_not", dict(with_not=False, desc_limit=40, summary_limit=60)),
    ("short_when", dict(with_not=False, desc_limit=20, summary_limit=40)),
    ("params_only", dict(with_not=False, desc_limit=20, summary_limit=30,
                         params_only=True)),
    # desc_only（2026-11-21 契约审查 P0-1）：name + 30 字摘要，参数只留类型。
    # 4 插件约 412 token，落在动态预算 420 内——比 name_only 的"描述全空"强，
    # 又比 params_only 的 718 省一半。模型至少能按摘要选插件。
    ("desc_only", dict(with_not=False, desc_limit=0, summary_limit=30,
                       params_only=True, params_bare=True)),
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


def _llm_params(m):
    """模型可见的参数：排除 `expose_to_llm: false` 的。

    有些参数是**危险开关或运维开关**，不该由模型决定：
      - e2s.overwrite：允许 DROP 重建受保护表 —— 绝不能靠模型猜；
      - 未来类似 "force"/"debug" 这类。
    这些参数仍走契约校验（pluginlib.validate 照样认），只是不写进 tool schema，
    既能避免模型乱填，也省下每次请求的固定 token 税。
    """
    params = m.get("params") or {}
    return {k: v for k, v in params.items()
            if not (isinstance(v, dict) and v.get("expose_to_llm") is False)}


def _tool_from_manifest(m, with_not=True, desc_limit=100, summary_limit=60):
    """把一份 manifest 压成一个 OpenAI tool。不放 examples（省 token）。"""
    parts = [_one_line(m.get("summary"), summary_limit)]
    if m.get("when_to_use"):
        parts.append("用：" + _one_line(m["when_to_use"], desc_limit))
    if with_not and m.get("when_not_to_use"):
        parts.append("不用：" + _one_line(m["when_not_to_use"], desc_limit))
    params = _llm_params(m)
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


def build_tools(manifests, budget=None):
    """manifest 摘要 → OpenAI tools。总 token 超预算时分级瘦身。

    budget 不传时按插件数动态算（见 token_budget）：基础 300 给 2 个插件，
    每多一个 +60。这样第 4 个插件（kb）不会把档位压到 description 全空的
    name_only（2026-11-21 契约审查 P0-1）。

    返回 (tools, info)。info 记录瘦身档位与估算 token，便于审计。
    """
    names = sorted(manifests)
    base_budget = TOOL_TOKEN_BUDGET
    if budget is None:
        budget = token_budget(len(names))
    tiers = TIERS
    chosen, est = None, None
    for tier_name, kw in tiers:
        kw = dict(kw)          # TIERS 是模块级常量，不能就地 pop
        summary_limit = kw.pop("summary_limit", 60)
        params_only = kw.pop("params_only", False)
        params_bare = kw.pop("params_bare", False)
        tools = []
        for n in names:
            m = manifests[n]
            if params_only:
                desc = _one_line(m.get("summary"), summary_limit) if summary_limit else ""
                llm_ps = _llm_params(m)
                if params_bare:
                    props = {k: {"type": (v or {}).get("type", "string")}
                             for k, v in llm_ps.items()}
                else:
                    props = {k: {"type": (v or {}).get("type", "string"),
                                 "description": _one_line((v or {}).get("desc", ""), 24)}
                             if summary_limit else {"type": (v or {}).get("type", "string")}
                             for k, v in llm_ps.items()}
                tools.append({
                    "type": "function",
                    "function": {
                        "name": m["name"],
                        "description": desc,
                        "parameters": {
                            "type": "object",
                            "properties": props,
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
                   "base_budget": base_budget,
                   "per_extra_plugin": TOOL_BUDGET_PER_EXTRA_PLUGIN,
                   "plugin_count": len(names),
                   "within_budget": est <= budget, "plugins": names,
                   "tool_chars": len(json.dumps(tools, ensure_ascii=False))}


# ---------------------------------------------------------------- prompts

DECISION_SYSTEM = """你是调度器。你只有插件，没有数据源。
规则：
1. 用户要取数、要统计、要导入表格 → 调对应插件。
   参数优先用用户原话；当前指令语义不完整时，先用会话上下文补全再传（见规则 6）。
2. 闲聊、问你能做什么、问概念 → 不调插件，直接用中文简短回答。
3. 每次最多调一个插件。
4. 用户话里出现的「XX库」「数据库 XX」或形如库名的标识（下划线连接的英文串），
   是 db 参数的值，不是文件名。这类词出现时说明用户已知库名，
   应直接把 db 填成它，不要反问用户要文件路径。
5. 只有当用户确实要给文件才需要 path；问数据不需要文件。
6. 【信息不全时按顺序处理，不许跳步】
   ① 先检索会话上下文（历史对话 / 上面的背景说明）里有没有：主语、指标、维度、
      时间范围、库名；
   ② 上下文里有的，就补全成完整问题直接调插件，不要反问用户；
   ③ 上下文里确实没有的，才向用户提问。一次只问真正缺的那一项，
      并给出可选答案（如「按城市 / 按商品 / 按订单」），让用户一句话能答完；
   ④ 用户答完直接执行，不要重复确认，也不要再问第二遍。
7. 只有"连查什么都不知道"（没有主语也没有指标）才提问。
   一个能合理推断的细节不值得停下来追问——先按最合理的理解查一次，
   在回答里说明你的假设即可。"""

# 轻量会话背景（2026-11-21）：非追问的独立问题也带一段"此前聊过什么"，
# 让模型在指令省略（如「按销售额排序」「广州的明细」）时能补全主语/维度。
# 关键是护栏句：防止模型拿背景里的旧结果直接当答案（实测多轮时
# LLM 看到历史就把独立数据问题答成"缺少数据库信息"或直接报旧数）。
HINT_GUARD_DECISION = (
    "【会话背景说明】下面是一段关于本次会话此前聊过什么的背景，仅供理解，"
    "不是本次要回答的问题。当前指令通常是一个独立的新问题：能查数就调工具查，"
    "不要依据背景里的旧结果直接作答。"
    "背景里提到的问题**都已经回答过了**——不要重新回答它们，"
    "也不要把它们合并进这次查询（例如当前问「哪个城市会员多」，"
    "不要顺手把上一轮的“总销售额”也算成一个字段）。"
    "只有当当前指令语义不完整（缺主语或缺维度，如「按销售额排序」「广州的明细」）时，"
    "才参考背景把它补全成完整问题后再调用插件。"
    "补全顺序同规则 6：背景里有的直接补全执行，背景里也没有的才问用户，"
    "一次只问真正缺的那一项。")
HINT_GUARD_SUMMARY = (
    "【会话背景说明】下面是本次会话此前的问答背景，仅供理解当前指令指的是什么；"
    "你的解读仍然只依据本次插件返回的数据，不要复述背景里的旧数字。")


def decision_messages(query, manifests, tools, history=None, context_hint="",
                      available_dbs=None):
    """hop1 的 messages。只含 manifest 摘要 + 用户指令 + 可选历史，不含任何表结构。

    history 只放最近几轮，且已经过 platform 层瘦身（每轮最多几行数据），
    避免把大结果集塞进决策 prompt。

    context_hint: 轻量会话背景（一行事实描述）。非追问的独立问题也带一点上文，
    注入 system 段而不是拼进用户指令——指令文本会被 nl2s 的
    BM25/FAQ 词法匹配当原文用，拼进去会污染。

    available_dbs: 平台按角色裁剪过的可用库（`allowed_dbs`）。2026-11-24 新增：
    以前库名只在**执行前**做回退（`main._exec` 里纠正模型臆造的 order_db），
    模型自己看不到有哪些库，于是反复反问"请告诉我库名"——用户明明在界面上
    选过库。实测「帮我看看售后」「查一下」都会先问库名，白白多一次兜底重跑。
    把库列表直接摊在这里，模型一步就知道能用什么。
    """
    sys = DECISION_SYSTEM
    if context_hint:
        sys += "\n\n" + HINT_GUARD_DECISION + "\n" + context_hint[:400]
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
    dbs = [str(d) for d in (available_dbs or []) if str(d).strip()]
    if dbs:
        lines.append("")
        lines.append("可用库：%s" % "、".join(dbs[:8]))
        lines.append("（用户没明确说库时，从上表里选一个填进 db，不要反问用户要库名）")
    lines.append("")
    # 不再把本机绝对路径写进 prompt：云端模型不需要，也不该知道
    # 服务器目录结构（审计 P2）。需要路径时只能由用户明确给出。
    lines.append("说明：用户没给文件路径时不要猜路径，直接说明需要用户提供。")
    lines.append("用户指令：%s" % query)

    msgs = [{"role": "system", "content": sys}]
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
3. 不要重写 SQL，不要输出大段原始 JSON，不要复述表名/耗时/修复次数等执行细节——那些不是答案的一部分。
4. 中文、简短、可用 Markdown 表格。
5. 用户问「最多/最高/最好/排名第一」且结果只有 1 行时，这一行就是答案：
   直接说明它和对应数值，不要说「只有一条无法判断」；结果多行才做对比。
6. 如果数据里带 verify_summary（系统对这次结果的校验结论），**必须用自然语言
   把它转述给用户**，放在回答开头或结尾。它是"这次结果可不可信"的判定，
   不能省略、不能改写成"数据没问题"、也不要提 verify_summary 这个字段名。
   典型场景：结果为空但过滤值在库里确实存在——要说清"不是没有数据，
   而是查询条件没对上/关联层级没展开"，并给出下一步建议。"""


FAIL_SYSTEM = """你是调度器，插件调用失败了，你要决定下一步。
只输出一个 JSON，不要解释：
{"action":"answer","answer":"给用户的中文回答"}
或
{"action":"retry","params":{改好的参数}}
判断依据：错误提示里明确说了该怎么改参数才 retry，否则 answer 并向用户说明。"""


def summary_messages(query, plugin, envelope, history=None, context_hint=""):
    """hop2 的 messages：喂插件 data + 可选历史。不喂源码。

    为什么要 history：用户可能问「这个数据说明什么」，
    模型需要知道上下文才能答得准。
    context_hint: 轻量会话背景，注入 system 段（见 decision_messages）。
    """
    meta = envelope.get("meta") or {}
    body = {"plugin": plugin,
            "elapsed_ms": meta.get("elapsed_ms"),
            "data": _shrink(envelope.get("data"))}
    sys = SUMMARY_SYSTEM
    if context_hint:
        sys += "\n\n" + HINT_GUARD_SUMMARY + "\n" + context_hint[:400]
    msgs = [{"role": "system", "content": sys}]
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


def _shrink(data, row_limit=SUMMARY_ROW_LIMIT, char_limit=SUMMARY_CHAR_LIMIT,
            mask=True):
    """结果集瘦身：行数上限 + 字符上限 + PII 脱敏。

    脱敏放在这里而不是插件里：插件返回的结果要原样给用户看（那是他自己的数据），
    真正"出内网"的是喂给云端模型的这一份。所以在组装 prompt 的最后一公里做。
    """
    if not isinstance(data, dict):
        return data
    out = {k: v for k, v in data.items()
           if k.lower() not in SUMMARY_STRIP_KEYS}
    if len(out) != len(data):
        out["_stripped_keys"] = sorted(set(data) - set(out))
    for key in ("rows", "records", "result", "data"):
        v = out.get(key)
        if isinstance(v, list):
            if mask:
                v = pii.mask_rows(v)
            if len(v) > row_limit:
                out[key] = v[:row_limit]
                out["_rows_dropped"] = len(v) - row_limit
            else:
                out[key] = v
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


def _json_fallback(query, manifests, tools, context_hint="", history=None,
                   available_dbs=None):
    """降级：不用 tools，让模型输出一段 JSON 决策。

    2026-11-24 修：原来这里**不接 history**，服务端不支持原生 function calling 时
    多轮上下文会整段丢掉（`decide` 原生路径有、降级路径没有），
    表现为"某些环境下追问突然什么都接不上"。现在两条路径吃同一份上下文。
    """
    compact = json.dumps([{"name": n,
                           "summary": _one_line(m.get("summary"), 40),
                           "when": _one_line(m.get("when_to_use"), 40),
                           "params": {k: ((v or {}).get("desc") or "")[:30]
                                      for k, v in (m.get("params") or {}).items()}}
                          for n, m in sorted(manifests.items())], ensure_ascii=False)
    sys = ("你是调度器。根据用户指令在插件里选一个，或选择不调。只输出一个 JSON，不要解释。\n"
           "格式：{\"action\":\"call\",\"plugin\":\"<名称>\",\"params\":{...},\"reason\":\"...\"}\n"
           "或：{\"action\":\"answer\",\"answer\":\"给用户的中文回答\"}\n"
           "可用插件：\n" + compact)
    dbs = [str(d) for d in (available_dbs or []) if str(d).strip()]
    if dbs:
        sys += ("\n可用库：%s（用户没明确说库时从这里选一个填进 db，"
                "不要反问用户要库名）" % "、".join(dbs[:8]))
    if context_hint:
        sys += "\n\n" + HINT_GUARD_DECISION + "\n" + context_hint[:400]
    msgs = [{"role": "system", "content": sys}]
    for h in (history or []):
        role = h.get("role")
        c = (h.get("content") or "").strip()
        if role in ("user", "assistant") and c:
            msgs.append({"role": role, "content": c})
    msgs.append({"role": "user", "content": query})
    r = llm.chat(msgs, tools=None, timeout=60, max_tokens=600)
    return r, msgs


def decide(query, manifests, tools=None, prefer_native=True, history=None,
           context_hint="", available_dbs=None):
    """hop1：主 LLM 决策。返回 Decision。

    优先原生 function calling；服务端明确不支持时自动降级为 JSON 决策，并记在 decision.hop。

    history: 最近几轮对话。追问「那广州呢」必须靠它才知道"那"指什么。
    context_hint: 轻量会话背景（非追问也带上文用），注入 system 段。
    available_dbs: 平台裁剪过的可用库名，摊进 prompt 免得模型反问"哪个库"。
    """
    d = Decision()
    tools = tools if tools is not None else build_tools(manifests)[0]
    msgs = decision_messages(query, manifests, tools, history=history,
                             context_hint=context_hint,
                             available_dbs=available_dbs)
    d.prompt_chars = llm._prompt_chars(msgs)

    # 降级标记到期就重试原生：别因为一次 400 永久走慢路径
    if (_NATIVE_TOOLS["supported"] is False
            and (time.time() - float(_NATIVE_TOOLS.get("failed_at") or 0))
            > NATIVE_TOOLS_TTL):
        _NATIVE_TOOLS["supported"] = None
        llm.warn("原生 function calling 降级已超 %ds，本次重新尝试" % NATIVE_TOOLS_TTL)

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
                _NATIVE_TOOLS["failed_at"] = time.time()
            elif e.status is None:
                # 网络错误不等于"服务端不支持 tools"。以前这里直接 raise，
                # 用户看到的是整个请求失败；现在本次走 JSON 降级，
                # 且不写死 supported=False（审计 P2）。
                llm.warn("原生决策网络失败（%s），本次改走 JSON 降级" % e)
            else:
                raise

    # 降级路径
    r, msgs = _json_fallback(query, manifests, tools, context_hint=context_hint,
                             history=history, available_dbs=available_dbs)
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

def parse_tool_call(msg, manifests):
    """把一条 assistant 消息解析成 Decision；不是工具调用就返回 None。

    给 agent loop 复用：hop1 和循环必须用**同一套**参数校正逻辑
    （_coerce_params 会补默认值、剔掉模型编的参数）。
    两套解析口径会带来"单跳能调、多步调不动"这种极难排查的差异。

    返回的 Decision 里 action 可能是 "call"（正常）或 "answer"
    （模型选了不存在的插件，reason 会写明），由调用方决定怎么处置。
    """
    d = Decision()
    if not _apply_tool_calls(d, msg, manifests):
        return None
    return d


def summarize(query, plugin, envelope, timeout=90, history=None,
              context_hint=""):
    """hop2：拿插件 data 做总结/分析。返回 (text, info)。"""
    msgs = summary_messages(query, plugin, envelope, history=history,
                            context_hint=context_hint)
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
            if k.startswith("_") or k.lower() in SUMMARY_STRIP_KEYS:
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
