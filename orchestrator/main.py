# -*- coding: utf-8 -*-
"""端到端入口：用户指令 → 主 LLM 决策 → 分发插件 → 主 LLM 总结 → 回答。

用法（cwd 用 agent-plugins/）::

    python -m orchestrator.main --query "帮我看看 excel_import 库里每个城市的订单数"
    python -m orchestrator.main --interactive
    python -m orchestrator.main --check                 # 只看插件发现 + tools 预算
    python -m orchestrator.main --query "..." --json    # 输出完整轨迹 JSON
    python -m orchestrator.main --query "..." --dry-run # 不真调插件

硬约束：一次规划内 LLM 调用 ≤ 2（决策 1 + 总结 1）；失败重试时用本地兜底总结，
不再加第三次 LLM 调用，所以总跳数永远是 1 或 2。
"""
import argparse
import json
import os
import sys
import time

try:
    from . import agent_loop, dispatch, paths, registry, render, route, router, tokens
except ImportError:  # 允许 python orchestrator/main.py 直接跑
    import agent_loop  # type: ignore
    import dispatch  # type: ignore
    import paths  # type: ignore
    import registry  # type: ignore
    import render  # type: ignore
    import route  # type: ignore
    import router  # type: ignore
    import tokens  # type: ignore


MAX_LLM_HOPS = 2


class Trace(object):
    """时序记录器：每跳一行，最后打印成表。"""

    def __init__(self):
        self.rows = []
        self.t0 = time.time()

    def add(self, step, ms, hop=0, detail=""):
        self.rows.append({"step": step, "hop": hop,
                          "ms": int(ms), "detail": detail})
        return self.rows[-1]

    def total_ms(self):
        return int((time.time() - self.t0) * 1000)

    def llm_hops(self):
        return sum(1 for r in self.rows if r["hop"] > 0)

    def table(self):
        w = max([len(r["step"]) for r in self.rows] + [4])
        out = ["%-*s  %-4s %8s  %s" % (w, "环节", "跳", "耗时ms", "说明"),
               "%s  %s %s  %s" % ("-" * w, "----", "--------", "-" * 30)]
        for r in self.rows:
            out.append("%-*s  %-4s %8d  %s" % (w, r["step"],
                                               r["hop"] or "-", r["ms"], r["detail"]))
        out.append("%-*s  %-4s %8d  %s" % (w, "总耗时", "-", self.total_ms(),
                                           "LLM 跳数 = %d" % self.llm_hops()))
        return "\n".join(out)


# ---------------------------------------------------------------- T0/T1 埋点
# 用户拍板定义（2026-11-25）：
#   T0 = 提问 → 首个可用结果（指标/缓存/规则快路径、单跳 ok 信封、
#        循环里首个 ok 信封都算）；
#   T1 = 提问 → 可信结果（单跳 = 执行 + verify 完成；循环 = 最后一步 + 总结完成）。
# 计时统一 time.perf_counter（单调钟，相对 handle 入口），单位毫秒。
# 不可信/失败轮 t1_ms = None，并在 t1_reason 写明原因——"没有值"必须显式，
# 不能拿 0 冒充"很快"。
# 开销：全程 2~4 次 perf_counter + 几次 dict 赋值，远小于 1ms。
# 为什么不能只看 envelope.ok：nl2s 的 verify 判 block 时信封仍是 ok=true
# （数据拿得到，只是不可信），只看 ok 会把"错的答案"记成可信。

def _t0t1_clock():
    """开一个 T0/T1 计时器（handle 入口调用一次）。"""
    return {"t0": time.perf_counter(), "t0_ms": None, "t1_ms": None}


def _t0t1_mark_t0(tc):
    """首个可用结果时刻（只记一次：多次可用结果取最早的）。"""
    if tc is not None and tc["t0_ms"] is None:
        tc["t0_ms"] = (time.perf_counter() - tc["t0"]) * 1000.0


def _t0t1_judge(env):
    """信封是否可信。返回 (trusted, reason)。

    不可信三类：没有 ok 信封 / 插件报错 / verify 判了 block。
    """
    if not isinstance(env, dict) or not env.get("ok"):
        code = ""
        if isinstance(env, dict):
            code = ((env.get("error") or {}).get("code") or "")
        return False, code or "no_ok_envelope"
    data = env.get("data")
    if isinstance(data, dict):
        v = data.get("verify")
        if isinstance(v, dict) and v.get("blocked"):
            blocks = [i for i in (v.get("issues") or [])
                      if isinstance(i, dict) and i.get("severity") == "block"]
            code = (blocks[0].get("code") if blocks else "") or "verify_blocked"
            return False, "verify_blocked:%s" % code
    return True, ""


def _t0t1_finish(result, tc, tr, t1_ok=None, reason=""):
    """收尾：把 T0/T1 写进 result 与 trace（每个 return 之前调用一次）。"""
    if tc is None:                 # 防御：没有计时器就什么也不记
        return result
    _t0t1_mark_t0(tc)              # 没命中任何快路径时 T0 = 本次结束时刻
    if t1_ok is None:
        t1_ok, reason = _t0t1_judge(result.get("raw_envelope")
                                    or result.get("envelope"))
    elif not t1_ok and not reason:
        reason = "untrusted"
    if t1_ok:
        tc["t1_ms"] = (time.perf_counter() - tc["t0"]) * 1000.0
    result["t0_ms"] = round(tc["t0_ms"], 3)
    result["t1_ms"] = None if tc["t1_ms"] is None else round(tc["t1_ms"], 3)
    result["t1_status"] = "trusted" if t1_ok else "untrusted"
    result["t1_reason"] = "" if t1_ok else str(reason)[:120]
    tr.add("T0/T1", int(result["t1_ms"] if result["t1_ms"] is not None
                        else result["t0_ms"]), 0,
           "T0=%.1fms T1=%s %s%s" % (
               result["t0_ms"],
               "null" if result["t1_ms"] is None else "%.1fms" % result["t1_ms"],
               result["t1_status"],
               ("（%s）" % result["t1_reason"]) if result["t1_reason"] else ""))
    return result


def _brief_envelope(env, limit=600):
    """信封的精简可打印版，避免把大结果集打到屏幕上。"""
    if not isinstance(env, dict):
        return env
    out = {"ok": env.get("ok"), "meta": env.get("meta")}
    if "error" in env:
        out["error"] = env["error"]
    d = env.get("data")
    if isinstance(d, dict):
        small = {}
        for k, v in d.items():
            if isinstance(v, list):
                small[k] = "<%d 行> %s" % (len(v), json.dumps(v[:1], ensure_ascii=False, default=str)[:80])
            elif isinstance(v, (int, float, str)) and len(str(v)) <= 200:
                small[k] = v
            else:
                small[k] = "<%s>" % type(v).__name__
        out["data"] = small
    else:
        out["data"] = d
    s = json.dumps(out, ensure_ascii=False, default=str)
    if len(s) > limit:
        out["_truncated"] = True
    return out


def _find_record(plugins_root, name):
    """按插件名找 PluginRecord（坏掉的目录放在 "!dir" 键下，也要能找到）。"""
    for rec in registry.discover(plugins_root).values():
        if rec.name == name or rec.dir_name == name:
            return rec
    return None


_MULTI_STEP_RE = None


def looks_multi_step(query):
    """问题是不是"要分几步做"。

    为什么需要：规则路由是**贪心**的——看到「订单数」就判成单次查询（置信度 0.9），
    把「先看各城市订单数，再告诉我最多的那个城市的退款总额」整句吞掉，
    结果只答了半句。实测就是这么错的。
    开循环时，这类问句必须先让给循环；关循环时行为不变。
    """
    global _MULTI_STEP_RE
    if _MULTI_STEP_RE is None:
        import re
        _MULTI_STEP_RE = re.compile(
            r"先.{0,20}再|然后再|接着|随后|分别|对比|比较|以及再|之后再"
            r"|第一步|第二步|两个问题|并且告诉")
    return bool(_MULTI_STEP_RE.search(query or ""))


def _with_db_hint(env, dbs):
    """NO_SCHEMA_FOUND 时把可用库清单写进 hint。

    为什么需要：模型臆造 `order_db` 后，插件原生提示只有"检查 db 参数名"，
    等于让模型继续猜。给出真实库名后，失败处置那一跳（或循环的下一步）
    才有机会改对——实测模型看到清单会主动换成 excel_import。
    """
    if not isinstance(env, dict) or env.get("ok") or not dbs:
        return env
    e = dict(env.get("error") or {})
    if e.get("code") != "NO_SCHEMA_FOUND":
        return env
    e["hint"] = "可用库：%s。请从中选择一个重试。" % "、".join(list(dbs)[:6])
    out = dict(env)
    out["error"] = e
    return out


def known_dbs(catalog_dir=None):
    """可用库清单：语义层配置 + catalog 子目录。

    为什么要有：模型几乎一定会把「订单」臆造成 `order_db`。
    平台层（server._known_dbs）会传 allowed_dbs 来纠正，但 CLI 不传，
    于是 CLI 里只能得到"catalog 里没有 order_db"——对用户毫无用处。
    这里在编排层自己算一份，两条入口行为一致。

    2026-11-21 契约审查 P0-2：这里以前 `from plugins.nl2s import metrics`，
    等于编排层直接读插件源码（违反契约「主 LLM 只读 manifest」）。现在改成
    **纯文件扫描**：语义层目录按 `SEMANTICS_DIR`（默认 data/semantics）取
    `<db>.json` 文件名，catalog 目录取子目录名。语义层与 catalog 都是契约
    §7 公开的数据交换格式，不需要 import 任何插件。
    """
    out = set()
    sem_dir = (os.environ.get("SEMANTICS_DIR")
               or os.path.join(paths.DATA_DIR, "semantics"))
    try:
        for fn in os.listdir(sem_dir):
            if fn.endswith(".json") and not fn.startswith("_"):
                out.add(fn[:-5])
    except OSError:
        pass
    base = catalog_dir or paths.CATALOG_DIR
    try:
        for name in os.listdir(base):
            if os.path.isdir(os.path.join(base, name)):
                out.add(name)
    except OSError:
        pass
    return tuple(sorted(x for x in out if x))


def llm_manifests(manifests):
    """去掉「只给页面/脚本直连」的插件，只留能进 LLM 工具清单的。

    为什么要有这个开关：e2s 的 path 参数是 data/uploads 下的真实文件路径，
    用户在对话里根本给不出来——模型看到这个工具只会做两件事：
    编一个不存在的路径，或者占着 tools token 预算不放。
    页面（platform_app）导入功能是直接按名字 dispatch 的，
    不经过模型，所以把它从工具清单里摘掉不影响任何功能。

    约定：manifest 里写 "expose_to_llm": false 即不进工具清单。
    """
    return {k: v for k, v in (manifests or {}).items()
            if v.get("expose_to_llm") is not False}


def _scan_plugins(plugins_root=None):
    """一次扫描同时拿到 manifests / problems / warnings。

    不直接用 registry.load() 是为了让 manifest 长度告警（warnings）也能
    暴露到 --check 和轨迹里——load() 只返回好/坏，warning 会被丢掉。
    """
    recs = registry.discover(plugins_root)
    manifests, problems, warnings = {}, [], []
    for rec in recs.values():
        if rec.ok:
            manifests[rec.name] = rec.manifest
            if rec.warnings:
                warnings.append({"name": rec.name, "warnings": list(rec.warnings)})
        else:
            problems.append(rec.to_dict())
    return manifests, problems, warnings


def _llm_unavailable(result, tr, exc, tc=None):
    """模型不可用（余额不足/网络/熔断）时的统一降级结果，绝不把栈抛给调用方。

    2026-11-21 实测：LLM 账户余额不足（HTTP 402）时，决策/总结/失败处置
    任一处都会抛 LLMError；平台层有兜底，但 CLI/脚本调用会直接崩。
    这里统一回复"现在还能用什么"，并如实标记 error=LLM_UNAVAILABLE。
    """
    msg = ("AI 服务暂时不可用：%s\n\n"
           "仍然可用：\n"
           "- 指标速查（如「本月销售额」「各城市订单数」，0 LLM）\n"
           "- 已缓存的问题\n"
           "- 固定写操作模板（仍需人工确认）\n\n"
           "服务恢复后重试；批量场景可设 PLATFORM_DEGRADED=1 走降级模式。" % exc)
    result["answer"] = msg
    result["error"] = "LLM_UNAVAILABLE"
    result["llm_hops"] = 0
    tr.add("LLM 降级", 0, 0, str(exc)[:160])
    tr.add("完成", 0, 0, "模型不可用，返回降级话术")
    _t0t1_finish(result, tc, tr, t1_ok=False, reason="llm_unavailable")
    result["trace"] = tr
    return result


def _apply_param_defaults(rec, params):
    """用 manifest 声明的 default 补全缺省参数。

    模型经常省略"有默认值"的参数（实测：kb 检索时不传 mode），而下游
    全按"参数存不存在"判断：
      - `GATE.needs_confirm` 把缺失的 mode 当成 import → **一次普通知识库检索
        被当成写操作，弹出「确认执行」卡片**（2026-11-24 截图实证）；
      - 插件实现各自另写一套兜底，行为不一致。
    在编排层唯一的执行入口补一次，比每个插件各兜一次可靠；
    补全后的参数也随 `result["decision"]` 返回，平台的确认判断拿到的是同一份。
    """
    p = dict(params or {})
    spec = (getattr(rec, "manifest", None) or {}).get("params") or {}
    for k, v in spec.items():
        if k in p:
            continue
        if isinstance(v, dict) and v.get("default") is not None:
            p[k] = v["default"]
    return p


def _should_try_rules(rule_router, history, context_hint, query,
                      degraded=False, multi=False):
    """有上下文时，规则路由还要不要先试？

    背景（2026-11-21 UX 实测）：context_hint 上线后，第一轮之后**所有**问题
    都跳过规则路由，导致完整问句也白付一次 LLM hop（+1~2s）。
    但规则看不到上文，省略式问句（「按销售额排序」「广州的明细」）交给规则
    会生成残缺 SQL。折中：
      - 完整问句（非省略式）仍走规则，保住延迟；
      - 省略式问句让给 LLM，由 context_hint 补全主语/维度；
      - 追问（history 非空）继续整体让给 LLM；降级模式规则是唯一零成本路径。
    """
    if not rule_router or multi:
        return False
    if degraded:
        return True
    if history:
        return False
    if not context_hint:
        return True
    return not route.looks_elliptical(query)


def handle(query, plugins_root=None, timeout_s=120, dry_run=False,
           allow_retry=True, use_native=True, trace=None, verbose=False,
           only_plugins=None, history=None, inproc=False, default_db=None,
           rule_router=True, allowed_dbs=None, degraded=False, use_loop=None,
           context_hint="", guard=None):
    """跑完一次调度，返回完整轨迹 dict。

    only_plugins: 只允许这些插件（角色权限用）。
    必须在**决策之前**裁剪——让主 LLM 看不到无权限的插件，
    比事后拦截更安全：模型不会因为"看得见但不给用"而反复尝试。

    history: 最近几轮的对话（[{"role","content"}]），给决策和分析用。
    为什么要传：追问「那广州呢」脱离上文无法理解，
    模型不知道"那"指什么，也没法从历史结果里取数。

    context_hint: 轻量会话背景（一行"此前聊过什么"，2026-11-21 新增）。
    给**非追问**的独立问题用：is_followup 宁丢不错，省略式问句
    （「按销售额排序」「广州的明细」）会被判成独立问题而丢光上文；
    这段背景经 system 通道注入决策/总结 prompt，让模型知道聊过什么、
    指令残缺时能补全。有背景时同样跳过规则路由（规则看不到上文），
    但它不进缓存、不进快路径，也不会像全量 history 那样诱导模型拿旧数据作答
    （护栏句写在 router.HINT_GUARD_DECISION 里）。

    default_db: 平台注入的默认库。规则路由用它填 db 参数，
    避免把「（默认库：xxx）」这种提示词塞进用户原话。

    rule_router: 先走确定性规则（选插件 + 填参数），未命中才调 LLM。
    规则命中时 hop1 从 3.7s 降到毫秒级，且参数可复现。

    degraded: 降级模式（模型不可用/主动限流时）。**一次 LLM 都不调**：
    只用规则路由选插件，用本地模板渲染结果，失败也只用规则总结。
    规则没命中就直接告诉用户"当前降级、这类问题答不了"，
    而不是发出去等 60 秒超时再失败——用户要的是快速明确，不是干等。
    能答的：高频指标（语义层）、已缓存问题、固定写操作模板。

    guard: 可选 (plugin, params) -> bool，**执行前**拦截写类调用。False/抛异常
    都表示必须先人工确认，本次不执行（fail-closed）。平台传 GATE.needs_confirm
    的取反语义进来，保证循环与单跳共用同一套闸门（2026-11-25 P0 修复）。

    use_loop: 走预算受限的工具循环（见 agent_loop.py）。None 表示读
    ORCH_AGENT_LOOP 环境变量。规则未命中才进循环，降级模式下强制不走。
    循环与固定两跳是**互斥**的两条路：循环里已经包含"决策→执行→再决策"，
    再叠一层 hop2 总结会重复调用模型。
    """
    tr = trace or Trace()
    result = {"query": query, "answer": "", "llm_hops": 0,
              "plugins_root": plugins_root or paths.PLUGINS_ROOT,
              "dispatch": None, "decision": None, "envelope": None,
              "retried": False, "error": None, "usage": {}}
    # T0/T1 埋点（2026-11-25）：t0_ms=提问→首个可用结果，t1_ms=提问→可信结果。
    # 失败/不可信轮 t1_ms=None 且 t1_reason 写明原因；字段始终存在，便于分桶统计。
    tc = _t0t1_clock()
    result["t0_ms"] = 0.0
    result["t1_ms"] = None
    result["t1_status"] = "pending"
    result["t1_reason"] = ""

    # ---- 0. 发现插件
    t = time.time()
    manifests, problems, warnings = _scan_plugins(plugins_root)
    if only_plugins is not None:
        allow = set(only_plugins)
        dropped = [k for k in manifests if k not in allow]
        manifests = {k: v for k, v in manifests.items() if k in allow}
        if dropped:
            tr.add("权限裁剪", 0, 0, "隐藏无权限插件：%s" % "、".join(sorted(dropped)))
    # 再摘掉"页面直连"的插件。顺序放在权限裁剪之后：
    # 前者是"你没权限"，后者是"模型不需要知道"，两件事不能混成一条日志。
    hidden = [k for k, v in manifests.items() if v.get("expose_to_llm") is False]
    if hidden:
        manifests = llm_manifests(manifests)
        tr.add("工具清单", 0, 0, "不暴露给模型：%s（由页面直连）"
               % "、".join(sorted(hidden)))
    tr.add("registry scan", int((time.time() - t) * 1000), 0,
           "发现 %d 个插件%s%s" % (
               len(manifests),
               ("，%d 个异常" % len(problems)) if problems else "",
               ("，%d 个 manifest 告警" % len(warnings)) if warnings else ""))
    result["registry"] = {"plugins": sorted(manifests), "problems": problems,
                          "warnings": warnings}

    if not manifests:
        tr.add("决策", 0, 1, "没有可用插件，直接回答")
        result["answer"] = "现在没有可用的插件，无法处理这个请求。"
        result["llm_hops"] = 0
        _t0t1_finish(result, tc, tr, t1_ok=False, reason="no_plugins")
        result["trace"] = tr
        return result

    # ---- 1. tools 定义
    t = time.time()
    tools, info = router.build_tools(manifests)
    tr.add("tools build", int((time.time() - t) * 1000), 0,
           "%d 个 tool，估算 %d token / 预算 %d（%s）"
           % (len(tools), info["est_tokens"], info["budget"], info["tier"]))
    result["tools_info"] = info

    # ---- 2. 决策：规则优先，LLM 兜底
    # 规则只做「选插件 + 填参数」，判不准就返回 None，走原来的 hop1。
    # 两个入口都产出同一个 Decision，后续分发/总结逻辑完全不变。
    t = time.time()
    d = None
    # 平台会传 allowed_dbs（已按角色裁剪）；CLI 不传。不传时用本地可用库兜底——
    # 否则模型臆造 order_db 后，CLI 只能回一句"没有这个库"，而服务端能自动纠正。
    # 行为一致性比"少读几个文件"重要：同一个问题在 CLI 和网页上应当同样能答。
    if allowed_dbs is None:
        allowed_dbs = known_dbs()
    loop_on = agent_loop.enabled() if use_loop is None else bool(use_loop)
    # 多步问句不交给规则路由：它是贪心的，会把「先查A再算B」吞成一次查询，
    # 只答半句还答得像模像样（实测踩过）。降级模式下没有循环，仍然交给规则。
    # 有历史（追问）或有轻量背景（非追问但聊过相关话题）都不走规则：
    # 规则看不到上文，容易把「那广州呢」判成闲聊，把「按销售额排序」
    # 当成独立指令生成残缺 SQL。但降级模式下必须放宽：规则是唯一不花钱的路，
    # 误判的代价（回一句"没听懂"）远小于"明明有模型限制却答不了"。
    multi = loop_on and not degraded and looks_multi_step(query)
    if _should_try_rules(rule_router, history, context_hint, query,
                         degraded=degraded, multi=multi):
        d = route.decide(query, manifests, default_db=default_db)
    if d is not None:
        tr.add("决策 规则", int((time.time() - t) * 1000), 0,
               "%s → %s（%s）" % (d.hop, d.plugin or d.action, d.reason[:80]))
    elif degraded:
        tr.add("决策 降级", int((time.time() - t) * 1000), 0,
               "降级模式且规则未命中，不调 LLM")
        result["llm_hops"] = 0
        result["degraded"] = True
        result["answer"] = (
            "当前是**降级模式**（模型服务不可用），这类问题需要模型理解。\n\n"
            "现在还能答的：\n"
            "- 常用指标：如「本月销售额」「各城市订单数」（走语义层，不调模型）\n"
            "- 问过并被缓存的问题\n"
            "- 固定的写操作模板（仍需人工确认）\n\n"
            "换一个更标准的问法，或等服务恢复后再问。")
        tr.add("完成", 0, 0, "降级模式，LLM 跳数 = 0")
        _t0t1_finish(result, tc, tr, t1_ok=False, reason="degraded_no_path")
        result["trace"] = tr
        return result
    elif loop_on:
        # 规则没命中（或本来就是多步问句）→ 进工具循环。这里**不**再走 router.decide：
        # 循环的第一次决策与 hop1 是同一件事，重复调用等于白烧一次。
        cap = agent_loop.config()["max_steps"]
        dbs = tuple(allowed_dbs or ())
        tr.add("决策 循环", int((time.time() - t) * 1000), 0,
               "%s，进入工具循环（上限 %d 步，可用库 %d 个）"
               % ("多步问句" if multi else "规则未命中", cap, len(dbs)))

        def _exec(name, params):
            """执行一个工具。权限/库名回退在这里统一处理，循环本身不管业务规则。"""
            rec = _find_record(plugins_root, name)
            if rec is None or not rec.ok:
                return ({"ok": False,
                         "error": {"code": "PLUGIN_UNAVAILABLE",
                                   "message": "插件 %s 当前不可用" % name,
                                   "hint": "换一个工具，或检查插件目录"}}, {})
            p = _apply_param_defaults(rec, params)
            # 与单跳路径同一套库名回退：模型会臆造 order_db，必须在执行前修正。
            # allowed_dbs 由平台传入；CLI 没传时用编排层自己算的清单补齐，
            # 否则 CLI 下这个纠正完全失效（实测：模型臆造 order_db 直接报 NO_SCHEMA）。
            if name in ("nl2s", "dml"):
                known = allowed_dbs or dbs
                db_now = str(p.get("db") or "").strip()
                if not db_now or (known and db_now not in known):
                    cand = default_db or (known[0] if len(known) == 1 else "")
                    if cand and (not known or cand in known):
                        p["db"] = cand
                        tr.add("库名回退", 0, 0, "%s → %s"
                               % (db_now or "<empty>", cand))
            env, info = dispatch.run(rec, p, timeout_s=timeout_s, dry_run=dry_run,
                                     plugins_root=plugins_root, inproc=inproc)
            # T0 埋点：循环里首个 ok 信封即"首个可用结果"（main 层包时间，
            # 不改 agent_loop.py —— 那边由 P0 guard 修复负责）。
            if isinstance(env, dict) and env.get("ok"):
                _t0t1_mark_t0(tc)
            # 库名还是不对时，把可用库清单塞进提示——循环的价值就在于
            # 模型看到这条提示后下一轮能自己改对，而不是反过来问用户"库叫什么"。
            return _with_db_hint(env, dbs), info

        try:
            res = agent_loop.run(query, manifests, tools=tools, history=history,
                                 execute=_exec, timeout_s=timeout_s, trace=tr,
                                 context_hint=context_hint,
                                 available_dbs=allowed_dbs, guard=guard)
        except router.LLMError as e:
            return _llm_unavailable(result, tr, e, tc=tc)
        for s in res.get("steps") or []:
            tr.add("步骤 %d · %s" % (s.get("step"), s.get("plugin") or "-"),
                   s.get("elapsed_ms") or 0, 0,
                   ("返回 %s 行" % s.get("row_count")) if s.get("ok")
                   else (s.get("error") or "失败"))
        result.update({k: res.get(k) for k in
                       ("answer", "plugin", "envelope", "raw_envelope",
                        "llm_hops", "usage", "steps", "stopped_by", "loop",
                        "decision", "needs_confirm", "guard_blocked")})
        tr.add("完成", 0, 0, "循环结束（%s），LLM 调用 %d 次"
               % (res.get("stopped_by"), res.get("llm_calls") or 0))
        # 循环 T1：最后一步 + 总结完成。模型没调工具直接作答也算有结论；
        # 其余（budget/timeout/llm_error 且无可信信封）判不可信。
        _stopped = res.get("stopped_by")
        if _stopped == "answer" and (res.get("answer") or "").strip():
            _t0t1_finish(result, tc, tr, t1_ok=True)
        elif _stopped == "need_confirm":
            # 写操作被闸门拦下：没执行、没数据，谈不上可信结果
            _t0t1_finish(result, tc, tr, t1_ok=False,
                          reason="guard_needs_confirm")
        else:
            _t0t1_finish(result, tc, tr,
                          reason="loop_%s" % (_stopped or "no_data"))
        result["trace"] = tr
        return result
    else:
        try:
            d = router.decide(query, manifests, tools, prefer_native=use_native,
                              history=history, context_hint=context_hint,
                              available_dbs=allowed_dbs)
        except router.LLMError as e:
            return _llm_unavailable(result, tr, e, tc=tc)
        tr.add("决策 hop1", int((time.time() - t) * 1000), 1,
               "%s → %s（模型 %dms, prompt %d 字符）"
               % (d.hop, d.plugin or d.action, d.llm_ms, d.prompt_chars))
    # 库名回退：LLM 会把「订单」臆造成 order_db；必须在插件执行前修正。
    # 平台传入 allowed_dbs（语义层已配置的库），未知库回退 default_db。
    if allowed_dbs and d.plugin in ("nl2s", "dml"):
        db_now = str((d.params or {}).get("db") or "").strip()
        if db_now not in allowed_dbs:
            cand = default_db if default_db in allowed_dbs else ""
            if cand:
                d.params = dict(d.params or {})
                d.params["db"] = cand
                tr.add("库名回退", 0, 0, "%s → %s" % (db_now or "<empty>", cand))
    result["decision"] = d.to_dict()
    # hop1 的 token 也要记：一次问数可能 hop1+hop2 两次调用，
    # 只统计其中一次会让成本低一半（对账时就对不上了）。
    _merge_usage(result, getattr(d, "usage", None))
    # 规则命中时 hop1 没有调模型，后续的 hop 计数要以此为基准。
    base_hops = 0 if d.hop == "rule" else 1

    # 不需要插件：直接答
    if d.action != "call" or not d.plugin:
        result["llm_hops"] = base_hops
        answer = d.answer or d.reason or "（模型没有给出回答）"
        if d.reason.startswith("模型选择了未知插件"):
            answer = "模型想调用不存在的插件 %r，没有执行。请换个说法。" % d.plugin
        result["answer"] = answer
        tr.add("完成", 0, 0, "未调用插件，LLM 跳数 = %d" % base_hops)
        # 没查数、只给了一句回答：T0 即此回答的时刻（收尾时补记），算可信答复
        _t0t1_finish(result, tc, tr, t1_ok=True)
        result["trace"] = tr
        return result

    record = _find_record(plugins_root, d.plugin)
    if record is None or not record.ok:
        result["llm_hops"] = base_hops
        result["error"] = "插件 %s 不可用" % d.plugin
        result["answer"] = "插件 %s 当前不可用（%s）。" % (
            d.plugin, (record.error if record else "未找到"))
        tr.add("完成", 0, 0, "插件不可用，未执行")
        _t0t1_finish(result, tc, tr, t1_ok=False, reason="plugin_unavailable")
        result["trace"] = tr
        return result

    # ---- 3. 分发（默认子进程；平台常驻服务可传 inproc=True）
    # 先补 manifest 默认值再分发：d.params 会随 result["decision"] 回给平台，
    # 平台的 GATE.needs_confirm 读的就是这一份——不补的话缺失的 mode
    # 会被当成 import（kb 检索被误判成写操作，实测踩过）。
    d.params = _apply_param_defaults(record, d.params)
    t = time.time()
    env, dinfo = dispatch.run(record, d.params, timeout_s=timeout_s,
                             dry_run=dry_run, plugins_root=plugins_root,
                             inproc=inproc)
    env = _with_db_hint(env, allowed_dbs)
    # T0 埋点：单跳路径首个 ok 信封即"首个可用结果"（指标/规则快路径走这条）
    if isinstance(env, dict) and env.get("ok"):
        _t0t1_mark_t0(tc)
    tr.add("分发 %s" % d.plugin, int((time.time() - t) * 1000), 0,
           "退出码 %s，%s" % (dinfo.get("exit_code"), dinfo.get("source")))
    result["dispatch"] = dinfo
    # envelope 有两个版本：
    #   envelope       = 精简版，打日志/展示用（长字段压成 "<str>"）
    #   raw_envelope   = 原始版，供采集知识库等需要真数据的地方用
    # 之前只留了精简版，导致采集知识库时拿到 "<str>"，静默采不到（实测踩过）。
    result["envelope"] = _brief_envelope(env)
    result["raw_envelope"] = env

    # ---- 4. hop2：成功总结 / 失败处置
    if env.get("ok"):
        # 判断走哪条路：
        #   direct  = 只要数据，直接渲染表格（0 秒、零误差）
        #   analyze = 要解读，LLM 分析（3 秒，但看得懂）
        #   summary = 其他情况，LLM 总结
        direct, why = render.should_answer_directly(query, d.plugin, env)
        want_analysis = render.wants_analysis(query)
        if degraded:
            # 降级模式：只出表格，不做解读——解读要调模型。
            direct, why, want_analysis = True, "降级模式：模板渲染", False

        # 要分析 -> 表格 + LLM 解读（两者都给，用户先看到数据再看解读）
        if want_analysis and d.plugin == "nl2s" and env.get("data"):
            t = time.time()
            table = render.build_answer(query, d.plugin, env, with_sql=False)
            analysis_text = ""
            try:
                # 用同层的 analysis，不再反向 import platform_app（审计 C3）
                from . import analysis as analysismod

                def _call_analysis(msgs, timeout=60):
                    # 包一层只为顺手把 usage 记下来：analysis 只需要文本，
                    # 但成本核算需要 token，不能在这一步丢掉。
                    r = router.llm.text(msgs, timeout=timeout)
                    _merge_usage(result, r.get("usage"))
                    return r["text"]

                analysis_text, ainfo = analysismod.analyze(
                    query, env.get("data") or {}, _call_analysis)
                # 规则路由命中时 hop1 是 0 次模型调用，解读才是第 1 次；
                # 硬编码 2 会让成本/延迟归因虚高（2026-11-23 修复）。
                analysis_hop = base_hops + 1
                tr.add("数据分析", int((time.time() - t) * 1000), analysis_hop,
                       "喂 %d 行，%dms" % (ainfo["rows_fed"], ainfo["elapsed_ms"]))
                result["llm_hops"] = analysis_hop
            except Exception as e:  # noqa: BLE001
                tr.add("数据分析", int((time.time() - t) * 1000), 0,
                       "失败：%s" % e)
                result["llm_hops"] = base_hops
            parts = [table, "", "---", "", "**分析**", "", analysis_text] \
                if analysis_text else [table]
            result["answer"] = "\n".join(parts)
            result["analysed"] = bool(analysis_text)
            tr.add("完成", 0, 0, "LLM 跳数 = %d" % result["llm_hops"])
            _t0t1_finish(result, tc, tr)
            result["trace"] = tr
            return result

        if direct:
            t = time.time()
            result["answer"] = render.build_answer(query, d.plugin, env)
            tr.add("直接渲染", int((time.time() - t) * 1000), 0,
                   "跳过 LLM（%s）" % why)
            # 规则命中/降级模式下 hop1 都没调模型，按 base_hops 如实记
            result["llm_hops"] = base_hops
            result["direct_render"] = True
            tr.add("完成", 0, 0, "LLM 跳数 = %d" % result["llm_hops"])
            _t0t1_finish(result, tc, tr)
            result["trace"] = tr
            return result

        t = time.time()
        try:
            answer, sinfo = router.summarize(query, d.plugin, env, history=history,
                                             context_hint=context_hint)
        except router.LLMError as e:
            return _llm_unavailable(result, tr, e)
        summary_hop = base_hops + 1
        tr.add("总结 hop2", int((time.time() - t) * 1000), summary_hop,
               "plugin.data → 回答（模型 %dms, prompt %d 字符）"
               % (sinfo["llm_ms"], sinfo["prompt_chars"]))
        result["llm_hops"] = summary_hop
        result["summary_info"] = sinfo
        _merge_usage(result, sinfo.get("usage"))
        result["answer"] = answer or router.rule_summary(query, d.plugin, env)
        tr.add("完成", 0, 0, "LLM 跳数 = %d" % summary_hop)
        _t0t1_finish(result, tc, tr)
        result["trace"] = tr
        return result

    # 失败：error.code / message / hint 原样回传，模型决定 retry 或 answer
    if degraded:
        # 降级模式没有模型可问：直接用规则总结错误，不重试（重试也大概率失败）。
        tr.add("失败处置 降级", 0, 0, "跳过 LLM，用规则总结")
        result["llm_hops"] = 0
        result["degraded"] = True
        result["answer"] = router.rule_summary(query, d.plugin, env)
        tr.add("完成", 0, 0, "降级模式，LLM 跳数 = 0")
        _t0t1_finish(result, tc, tr, t1_ok=False, reason="degraded_failed")
        result["trace"] = tr
        return result

    t = time.time()
    try:
        f = router.handle_failure(query, d.plugin, d.params, env)
    except router.LLMError as e:
        return _llm_unavailable(result, tr, e, tc=tc)
    failure_hop = base_hops + 1
    tr.add("失败处置 hop2", int((time.time() - t) * 1000), failure_hop,
           "error 原样回传后模型选择：%s（模型 %dms）" % (f["action"], f["llm_ms"]))
    result["llm_hops"] = failure_hop
    result["failure_plan"] = {k: v for k, v in f.items() if k != "usage"}
    _merge_usage(result, f.get("usage"))

    if f["action"] == "retry" and allow_retry and not dry_run:
        # 只在出错且模型明确要求换参数时重试一次；重试后的收尾不调 LLM（保总跳数=2）
        fixed, problems2 = router._coerce_params(manifests[d.plugin], f["params"])
        if problems2:
            tr.add("重试前校验", 0, 0, "改后参数仍不合格：%s" % "; ".join(problems2))
        fixed = _apply_param_defaults(record, fixed)
        t = time.time()
        env2, dinfo2 = dispatch.run(record, fixed, timeout_s=timeout_s,
                                    plugins_root=plugins_root, inproc=inproc)
        tr.add("重试 %s" % d.plugin, int((time.time() - t) * 1000), 0,
               "模型改参重试，退出码 %s" % dinfo2.get("exit_code"))
        result["dispatch"] = dinfo2
        result["envelope"] = _brief_envelope(env2)
        result["raw_envelope"] = env2
        result["retried"] = True
        result["answer"] = router.rule_summary(query, d.plugin, env2)
    else:
        result["answer"] = (f["answer"] or "").strip() or \
            router.rule_summary(query, d.plugin, env)

    tr.add("完成", 0, 0, "LLM 跳数 = %d（重试路径用本地兜底总结，未加第三次调用）"
           % failure_hop)
    # 重试成功时 T0 在重试信封处补记（首个可用结果），T1 到此收尾
    _retry_env = result.get("raw_envelope")
    if result.get("retried") and isinstance(_retry_env, dict)             and _retry_env.get("ok"):
        _t0t1_mark_t0(tc)
    _t0t1_finish(result, tc, tr)
    result["trace"] = tr
    return result


# ---------------------------------------------------------------- 用量记账

def _merge_usage(result, usage):
    """把一次模型调用的 usage 累加进 result["usage"]。

    为什么需要累加而不是覆盖：一次问数可能 hop1 + hop2 两次调用，
    只取最后一次会让成本少算一半；重试路径还会再多一次。
    字段名跟随 OpenAI 兼容协议（prompt_tokens/completion_tokens/total_tokens），
    不同厂商可能缺字段，缺就按 0 处理，不让记账把主流程搞挂。
    """
    if not isinstance(usage, dict) or not usage:
        return
    acc = result.setdefault("usage", {})
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        try:
            acc[k] = int(acc.get(k) or 0) + int(usage.get(k) or 0)
        except (TypeError, ValueError):
            continue
    # 有的服务只给 total，不拆 prompt/completion；补一个 total 便于对账
    if not acc.get("total_tokens"):
        acc["total_tokens"] = int(acc.get("prompt_tokens") or 0) + \
            int(acc.get("completion_tokens") or 0)


# ---------------------------------------------------------------- 展示

def print_result(r, trace, verbose=True):
    print("")
    print("指令  : %s" % r["query"])
    if verbose and r.get("decision"):
        d = r["decision"]
        print("决策  : %s | 跳=%s | 插件=%s | 参数=%s"
              % (d["action"], d["hop"], d["plugin"] or "-",
                 json.dumps(d["params"], ensure_ascii=False) if d["params"] else "{}"))
        if d.get("reason"):
            print("理由  : %s" % d["reason"])
        if d.get("problems"):
            print("提示  : %s" % "; ".join(d["problems"]))
    if r.get("envelope") is not None:
        env = r["envelope"]
        if env.get("ok"):
            print("插件  : ok=true  %s" % json.dumps(env.get("data"), ensure_ascii=False)[:200])
        else:
            print("插件  : ok=false %s" % json.dumps(env.get("error"), ensure_ascii=False))
    if r.get("retried"):
        print("重试  : 是（模型改参数重试一次）")
    print("")
    print("回答  :")
    for line in (r.get("answer") or "").splitlines():
        print("  " + line)
    print("")
    print(trace.table())


def cmd_check(plugins_root=None, measure=False):
    manifests, problems, warnings = _scan_plugins(plugins_root)
    # 预算必须按"模型实际看到的清单"算：拿全量算会把 e2s 也算进去，
    # 报出来的 tools token 比真实请求大，调预算时会误判。
    visible = llm_manifests(manifests)
    hidden = sorted(set(manifests) - set(visible))
    tools, info = router.build_tools(visible)
    out = {"plugins_root": plugins_root or paths.PLUGINS_ROOT,
           "plugins": {n: {"version": m.get("version"), "summary": m.get("summary")}
                       for n, m in manifests.items()},
           "llm_hidden": hidden,
           "problems": problems, "manifest_warnings": warnings,
           "tools_info": info,
           "decision_prompt_est_tokens": tokens.estimate_json(
               router.decision_messages("示例指令", visible, tools))}
    if not manifests:
        out["tools_budget_measured"] = {"ok": False, "error": "没有插件，无需测量"}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    out["llm"] = router.llm.config_summary()
    if measure:
        out["tools_budget_measured"] = tokens.measure_tools_budget(
            router.decision_messages("示例指令", visible, tools), tools)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if manifests else 1


# ---------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="orchestrator —— 主 LLM 调度器（manifest → 决策 → 分发 → 总结）")
    ap.add_argument("--query", "-q", help="单次指令")
    ap.add_argument("--interactive", "-i", action="store_true", help="交互模式")
    ap.add_argument("--json", action="store_true", help="输出完整轨迹 JSON")
    ap.add_argument("--dry-run", action="store_true", help="不真调插件")
    ap.add_argument("--no-retry", action="store_true", help="失败后不重试")
    ap.add_argument("--no-native-tools", action="store_true",
                    help="强制走 JSON 降级决策")
    ap.add_argument("--timeout", type=int, default=120, help="单次插件超时秒数")
    ap.add_argument("--plugins-root", default=None, help="插件根目录（测试用）")
    ap.add_argument("--check", action="store_true", help="只检查插件发现与 tools 预算")
    ap.add_argument("--measure-budget", action="store_true",
                    help="配合 --check：实测 tools 字段 token 数")
    ap.add_argument("--quiet", "-v0", action="store_true", help="只打印回答")
    args = ap.parse_args(argv)

    def emit(text):
        sys.stdout.write(text + ("\n" if not text.endswith("\n") else ""))
        sys.stdout.flush()

    if args.check:
        return cmd_check(args.plugins_root, measure=args.measure_budget)

    def run_once(q):
        try:
            r = handle(q, plugins_root=args.plugins_root, timeout_s=args.timeout,
                       dry_run=args.dry_run, allow_retry=not args.no_retry,
                       use_native=not args.no_native_tools)
        except router.LLMError as e:
            # 2026-11-21 实测：LLM 账户余额不足（HTTP 402）时 CLI 直接抛栈。
            # 平台侧有降级话术，CLI 也必须给人话——用户要的是"现在还能用什么"。
            msg = ("AI 服务暂时不可用（%s）。\n\n"
                   "仍然可用：\n"
                   "- 指标速查：如「本月销售额」「各城市订单数」（0 LLM）\n"
                   "- 已缓存的问题\n"
                   "- 固定写操作模板（仍会要求确认）\n\n"
                   "服务恢复后重试；或设 `PLATFORM_DEGRADED=1` / 用平台降级模式。" % e)
            if args.json:
                emit(json.dumps({"ok": False, "answer": msg,
                                 "error": "LLM_UNAVAILABLE"},
                                ensure_ascii=False, indent=2))
            elif args.quiet:
                emit(msg)
            else:
                emit(msg)
            return None
        tr = r["trace"]
        r_out = {k: v for k, v in r.items() if k != "trace"}
        r_out["timings"] = tr.rows
        r_out["total_ms"] = tr.total_ms()
        if args.json:
            emit(json.dumps(r_out, ensure_ascii=False, indent=2, default=str))
        elif args.quiet:
            emit(r.get("answer") or "")
        else:
            print_result(r, tr)
        return r

    if args.query:
        r = run_once(args.query)
        return 0 if r is not None else 1

    if args.interactive or (not args.query and sys.stdin.isatty()):
        print("orchestrator 交互模式（:quit 退出，:status 看预算）")
        while True:
            try:
                q = input("\n你> ").strip()
            except (EOFError, KeyboardInterrupt):
                print("")
                break
            if not q:
                continue
            if q in (":quit", ":q", "exit", "quit"):
                break
            if q == ":status":
                cmd_check(args.plugins_root)
                continue
            run_once(q)
        return 0

    # 从 stdin 读一条指令
    data = sys.stdin.read().strip()
    if data:
        run_once(data)
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main())
