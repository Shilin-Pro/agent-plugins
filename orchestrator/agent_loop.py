# -*- coding: utf-8 -*-
"""预算受限的工具循环（Agent Loop）。

现状与为什么要改
----------------
原链路是**固定两跳**：hop1 让模型选一个插件一次填完参数 → 执行 → hop2 总结。
它解决不了三类真实问题：

  1. 查完还得再算一步（先取两个时间段的数据，再算同比）；
  2. 第一次工具报错后需要"看错误再换写法"，而失败处置只允许改参数重试一次；
  3. 一个问题需要两个不同来源（指标 + 知识库口径）拼起来。

所以把 hop1 换成循环：模型每轮看到**上一轮的真实结果**，再决定下一步。
高频问题仍走语义层/缓存（61ms 那条路一行没动），只有落到 LLM 的问题才进循环。

为什么是 3 步（MAX_STEPS=3）
---------------------------
「步」= 一次工具调用轮次。3 步意味着 LLM 调用最多 3（决策）+ 1（总结）= 4 次。

- 现有业务只需要 2 步：查一次 + 按结果再查一次（或查 + 知识库）。
  3 步留 1 次余量给"第一次工具报错、换个写法"。
- 成本与延迟：实测单跳决策 ~1.2s、带纠错 ~3s。放到 4 步，最坏路径会多出
  2~3 次云端调用，P95 直接翻倍；而这个项目 62.5% 的提问走 0 跳，
  进循环的本来就是少数，没必要为极少数长尾把上限抬高。
- 可验证性：3 步的"步数分布"能落进 0/1/2/3 四个桶，评测题也能覆盖；
  4 步会让长尾吃满预算，评测集得额外加多步题才测得出来。

先按 3 步上，并且**记录撞上限的比例**（stopped_by="budget"）。
如果这个比例持续超过 10%，再考虑调到 4——用数据决定，不拍脑袋。

硬约束（都在代码里，不靠提示词）
-----------------------------
- 步骤上限：MAX_STEPS（默认 3，可用 ORCH_LOOP_MAX_STEPS 覆盖，上限 5）
- LLM 调用上限：MAX_STEPS + 1（+1 是最后那次总结）
- 总预算：deadline，超时立刻停，用已有结果总结
- 未注册工具：不执行，把"可用工具清单"喂回模型（算一步，耗预算）
- 一次只执行第一个 tool_call：多工具并行会打满连接池，且结果顺序难对齐
- 工具失败不是异常：把 error 原样喂回，让模型自己改
"""
import json
import os
import time

try:
    from . import pii, router
    from .llm import LLMError
except ImportError:  # 允许 python orchestrator/agent_loop.py 直接跑（测试也是这么加载的）
    import pii  # type: ignore
    import router  # type: ignore
    from llm import LLMError  # type: ignore

MAX_STEPS = 3
HARD_MAX_STEPS = 5          # 配置上限，防止有人把 env 写成 100
PER_CALL_TIMEOUT_S = 45     # 单次决策调用超时（比单跳的 60s 紧，因为可能要调多次）
OBS_MAX_ROWS = 20           # 喂回模型的样本行数
OBS_MAX_CHARS = 4000        # 单条观察的字符上限，防止大结果撑爆上下文


def config():
    """读环境配置。非法值一律退回默认，不让配置错误把主链路搞挂。"""
    raw = (os.environ.get("ORCH_LOOP_MAX_STEPS") or "").strip()
    try:
        steps = int(raw) if raw else MAX_STEPS
    except ValueError:
        steps = MAX_STEPS
    steps = max(1, min(steps, HARD_MAX_STEPS))
    return {"max_steps": steps}


def enabled():
    """循环默认关闭。开着的时候是新链路，关掉一行 env 就回退固定两跳。"""
    return (os.environ.get("ORCH_AGENT_LOOP") or "").strip().lower() in (
        "1", "true", "yes", "on")


def _assistant_msg(msg):
    """把 assistant 消息原样写回对话，保留 reasoning_content。

    DeepSeek 官方文档：思考模式下带 tools 的请求，**后续轮必须把
    reasoning_content 原样回传**，否则返回 400。默认关闭思考时没有这个字段，
    但一旦有人设 LLM_ENABLE_THINKING=1，少了它整个循环直接挂。
    """
    out = {"role": "assistant", "content": msg.get("content") or "",
           "tool_calls": msg.get("tool_calls") or []}
    if msg.get("reasoning_content"):
        out["reasoning_content"] = msg["reasoning_content"]
    return out


def observation(env, max_rows=OBS_MAX_ROWS):
    """把插件信封压成模型能读的观察。

    为什么不能直接用 _brief_envelope：它把 rows 换成 "<3 行>"，
    模型看不到数据就没法做第二步（"哪个城市最高" → 需要看到数字）。
    但也不能全量喂：一次 nl2s 可能回 100 行，几轮下来上下文就爆了。
    所以给列名 + 前 N 行 + 总行数 + 已截断标记。

    PII（2026-11-23 审查 P0）：这里必须过 pii.mask_rows。hop2 的
    router._shrink 和 analysis 都脱敏了，唯独循环这条路曾经把
    姓名/手机号/地址原样塞进 tool message 发给云端——循环一开就是
    合规事故。模型只需要"分布和数量"，不需要真名真号。
    """
    env = env if isinstance(env, dict) else {}
    if not env.get("ok"):
        e = env.get("error") or {}
        return {"ok": False,
                "error": {"code": e.get("code") or "UNKNOWN",
                          "message": (e.get("message") or "")[:400],
                          "hint": (e.get("hint") or "")[:200]}}
    d = env.get("data") or {}
    rows = d.get("rows")
    if not isinstance(rows, list):
        rows = []
    sample = pii.mask_rows(rows[:max_rows])
    out = {"ok": True,
           "columns": d.get("columns") or [],
           "row_count": int(d.get("row_count") or len(rows)),
           "rows": sample,
           "truncated": len(rows) > max_rows,
           "pii_masked": True,
           "sql": (d.get("sql") or "")[:600]}
    for k in ("metric_name", "metric_unit", "path"):
        if d.get(k):
            out[k] = d[k]
    text = json.dumps(out, ensure_ascii=False, default=str)
    if len(text) > OBS_MAX_CHARS:
        out["rows"] = sample[:3]        # 必须用已脱敏的 sample，不能再碰原始 rows
        out["truncated"] = True
        out["note"] = "结果过长，只回前 3 行"
        text = json.dumps(out, ensure_ascii=False, default=str)
        if len(text) > OBS_MAX_CHARS:
            out.pop("rows", None)
            out["note"] = "结果过长，行数据已省略，请按 row_count 判断"
    return out


def run(query, manifests, tools=None, history=None, execute=None,
        max_steps=None, timeout_s=120, deadline_s=None, trace=None,
        context_hint="", available_dbs=None, guard=None):
    """跑一次工具循环。返回 dict（字段与 main.handle 的结果对齐）。

    execute: 必传，(plugin, params) -> (env, info)。由 main 注入，
             这样本模块不依赖 main，也不会造成循环 import。
    context_hint: 轻量会话背景，注入首步决策 prompt（见 router.decision_messages）。
    available_dbs: 可用库名，摊进决策 prompt（免模型反问"哪个库"）。
    guard: 可选 (plugin, params) -> bool 执行前拦截回调。返回 False 表示这个调用
           必须先人工确认，本次不执行。**抛异常按 False 处理（fail-closed）**。
           平台注入它来复用 GATE.needs_confirm，保证循环与单跳用同一套闸门。
    """
    if execute is None:
        raise ValueError("agent_loop.run 需要 execute 回调")
    cfg = config()
    steps_cap = max(1, int(max_steps or cfg["max_steps"]))
    tools = tools if tools is not None else router.build_tools(manifests)[0]
    t0 = time.time()
    deadline = t0 + float(deadline_s or timeout_s)

    msgs = router.decision_messages(query, manifests, tools, history=history,
                                    context_hint=context_hint,
                                    available_dbs=available_dbs)
    steps = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    llm_calls = 0
    stopped_by = "budget"
    answer = ""
    last_env = None
    last_plugin = ""
    last_decision = None      # 最后一步实际执行的调用决策（回流给平台闸门/RBAC）
    confirm_blocked = None    # 被 guard 拦下的写调用（未执行）

    def _merge(u):
        if not isinstance(u, dict):
            return
        for k in usage:
            try:
                usage[k] += int(u.get(k) or 0)
            except (TypeError, ValueError):
                pass

    for i in range(steps_cap):
        remain = deadline - time.time()
        if remain <= 1:
            stopped_by = "timeout"
            break
        call_timeout = int(min(PER_CALL_TIMEOUT_S, max(5, remain)))
        try:
            r = router.llm.chat(msgs, tools=tools, tool_choice="auto",
                                timeout=call_timeout, max_tokens=800)
            llm_calls += 1
            _merge(r.get("usage"))
        except LLMError:
            # 模型不可用：把已经拿到的结果交回去总结，不要让整次请求失败。
            # 一条都没执行时原样抛出，交给上层走降级提示（那里话说得更准）。
            if not steps:
                raise
            stopped_by = "llm_error"
            break

        msg = r.get("message") or {}
        d = router.parse_tool_call(msg, manifests)
        if d is None:
            # 模型直接回答（没调工具）
            answer = (msg.get("content") or "").strip()
            stopped_by = "answer"
            break

        if d.action != "call" or not d.plugin:
            # 模型点名了不存在的工具。不执行，把可用清单喂回去——
            # 这比直接失败有用：模型下一轮通常会改成正确工具名。
            err = {"ok": False, "error": {
                "code": "UNKNOWN_TOOL",
                "message": "工具 %r 不存在" % (d.plugin or ""),
                "hint": "可用工具：%s" % "、".join(sorted(manifests))}}
            msgs.append(_assistant_msg(msg))
            for tc in (msg.get("tool_calls") or []):
                msgs.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                             "content": json.dumps(err, ensure_ascii=False)})
            steps.append({"step": i + 1, "plugin": d.plugin, "ok": False,
                          "error": "UNKNOWN_TOOL", "elapsed_ms": 0})
            continue

        t1 = time.time()
        # 执行前拦截（2026-11-25 P0）：写类调用必须先过平台闸门。
        # 以前循环内直接 execute，平台的 GATE.needs_confirm 根本看不到 →
        # ORCH_AGENT_LOOP=1 时 dml/e2s/kb 写操作绕过人工确认直接落库。
        if guard is not None:
            try:
                allowed = guard(d.plugin, d.params)
            except Exception as ge:  # noqa: BLE001  fail-closed：异常一律当"需确认"
                allowed = False
                confirm_blocked = {"plugin": d.plugin, "params": d.params,
                                   "reason": "guard_error: %s" % ge}
                steps.append({"step": i + 1, "plugin": d.plugin, "ok": False,
                              "error": "WRITE_CONFIRM_REQUIRED", "elapsed_ms": 0})
            else:
                if not allowed:
                    confirm_blocked = {"plugin": d.plugin, "params": d.params,
                                       "reason": "needs_confirm"}
                    steps.append({"step": i + 1, "plugin": d.plugin, "ok": False,
                                  "error": "WRITE_CONFIRM_REQUIRED", "elapsed_ms": 0})
            if confirm_blocked is not None:
                # 写操作没执行：不当成工具错误喂回让模型换写法（那会绕成第二条路），
                # 直接收尾，把未执行的决策交回平台建确认卡。
                stopped_by = "need_confirm"
                last_decision = {"action": "call", "plugin": d.plugin,
                                 "params": dict(d.params or {}), "hop": "loop"}
                break
        env, _info = execute(d.plugin, d.params)
        last_env, last_plugin = env, d.plugin
        last_decision = {"action": "call", "plugin": d.plugin,
                         "params": dict(d.params or {}), "hop": "loop"}
        obs = observation(env)
        steps.append({"step": i + 1, "plugin": d.plugin, "ok": bool(env.get("ok")),
                      "error": (env.get("error") or {}).get("code") or "",
                      "row_count": (obs or {}).get("row_count", 0),
                      "elapsed_ms": int((time.time() - t1) * 1000)})

        # 把这一轮写回对话：assistant 的 tool_calls + 每个调用的结果。
        # 必须成对出现，少一个 tool 消息服务端会直接 400。
        calls = msg.get("tool_calls") or []
        msgs.append(_assistant_msg(msg))
        payload = json.dumps(obs, ensure_ascii=False, default=str)
        for tc in calls:
            msgs.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                         "content": payload})

    # ---- 收尾
    if stopped_by == "answer":
        pass
    elif last_env is not None:
        # 预算用尽/超时/模型报错：拿最后一轮的真实结果做总结。
        # 这是第 steps_cap+1 次调用，也是"LLM ≤ 4"的由来。
        remain = deadline - time.time()
        try:
            if remain > 2:
                text, info = router.summarize(
                    query, last_plugin, last_env, timeout=int(max(5, remain)))
                llm_calls += 1
                _merge(info.get("usage"))
                answer = text or router.rule_summary(query, last_plugin, last_env)
            else:
                answer = router.rule_summary(query, last_plugin, last_env)
        except Exception:  # noqa: BLE001  总结失败不能把数据一起丢了
            answer = router.rule_summary(query, last_plugin, last_env)
        if stopped_by == "budget":
            answer += ("\n\n> 已达到 %d 步上限。如果还需要继续分析，"
                       "把问题拆小一点再问。" % steps_cap)
    else:
        answer = "我尝试了几种取数方式都没成功，没能拿到可用数据。"

    return {
        "query": query,
        "answer": answer,
        "plugin": last_plugin,
        # 2026-11-25 P0：循环必须把决策交回平台，否则平台的 RBAC/写闸门
        # 看不到 plugin，写操作就成了"循环内部直接执行"的法外之地。
        "decision": last_decision,
        "needs_confirm": confirm_blocked,
        "guard_blocked": confirm_blocked is not None,
        "envelope": last_env,
        "raw_envelope": last_env,
        "llm_hops": llm_calls,
        "llm_calls": llm_calls,
        "steps": steps,
        "stopped_by": stopped_by,
        "usage": usage,
        "loop": True,
        "elapsed_ms": int((time.time() - t0) * 1000),
    }
