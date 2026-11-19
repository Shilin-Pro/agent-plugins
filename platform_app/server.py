# -*- coding: utf-8 -*-
"""agent 调度平台 —— HTTP 服务（标准库，零依赖）。

接口：
  GET  /                       前端页面
  GET  /api/health             健康检查 + 插件清单
  GET  /api/sessions           会话列表
  POST /api/sessions           新建会话
  DELETE /api/sessions/<id>    删除会话
  GET  /api/sessions/<id>      会话详情（含消息）
  POST /api/chat               发消息（核心）
  GET  /api/pending            待确认写操作
  POST /api/confirm/<pid>      确认执行写操作
  POST /api/cancel/<pid>       取消待确认
  GET  /api/audit              审计流水
"""
import json
import os
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from orchestrator import main as orch  # noqa: E402
from orchestrator import registry as oreg  # noqa: E402
from orchestrator import paths as opaths  # noqa: E402
from orchestrator import dispatch as odispatch  # noqa: E402
from platform_app import gate as gatemod  # noqa: E402
from platform_app import rbac as rbacmod  # noqa: E402
from platform_app import auth as authmod  # noqa: E402
from platform_app import qcache  # noqa: E402
from platform_app import analysis as analysismod  # noqa: E402
from platform_app import context as ctxmod  # noqa: E402
from platform_app import store as storemod  # noqa: E402

DATA_DIR = os.path.join(ROOT, "data", "platform")
STORE = storemod.Store(os.path.join(DATA_DIR, "platform.db"))
GATE = gatemod.Gate()
CACHE = qcache.QueryCache(STORE)


def _json_serial(obj):
    """把 datetime/Decimal 等转成可 JSON 的类型。"""
    from datetime import date, datetime
    from decimal import Decimal
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    return str(obj)


def _preview_write(plugin, params):
    """对写操作做预演（dml 默认 dry_run=true 就是预演）。"""
    try:
        rec = orch._find_record(opaths.PLUGINS_ROOT, plugin)
        if rec is None:
            return None
        dry = dict(params)
        dry["dry_run"] = True
        env, info = odispatch.run(rec, dry, timeout_s=60,
                                  plugins_root=opaths.PLUGINS_ROOT)
        if env.get("ok"):
            return env.get("data")
        return {"error": env.get("error")}
    except Exception as e:  # noqa: BLE001
        return {"error": {"code": "PREVIEW_FAILED", "message": str(e)}}


def _intent_of(plugin, params, question):
    """把问题归一化成意图关键词，供统计用。"""
    if plugin == "dml":
        return "write:" + str((params or {}).get("task") or "")
    if plugin == "e2s":
        return "import"
    q = (question or "").strip()
    for kw, tag in (("订单", "query:order"), ("客户", "query:customer"),
                    ("商品", "query:product"), ("销售", "query:sales"),
                    ("退款", "query:refund"), ("评价", "query:review"),
                    ("城市", "query:geo"), ("分类", "query:category"),
                    ("发货", "query:shipment"), ("支付", "query:payment")):
        if kw in q:
            return tag
    return "query:other"


# 写意图判定。教训：不能只看"退款""发货"这类名词，
# 因为「退款金额最多的订单」是查询，「处理退款」才是写操作（实测误判过）。
# 所以只认**明确的写动作短语**，并且要排除查询式疑问。
WRITE_PHRASES = (
    "标记为", "标记成", "改成", "改为", "修改成", "修改订单", "更新订单",
    "删除订单", "取消订单", "把订单", "帮我把", "给我把",
    "处理退款", "退款完成", "确认退款", "通过退款",
    "加备注", "备注一下", "追加备注", "添加备注",
    "调整金额", "改金额", "修改金额", "补差价",
    "升级会员", "改等级", "设置等级", "调整等级",
    "发货", "标记发货",
)
# 出现这些词基本可以确定是查询，直接判读
READ_MARKERS = (
    "多少", "哪些", "哪个", "是什么", "怎么样", "怎么", "如何", "为什么",
    "统计", "查询", "查一下", "查看", "看看", "列出", "排行", "排名",
    "最多", "最少", "最高", "最低", "平均", "总和", "合计", "占比", "趋势",
)


def _looks_like_write(text):
    """判断是不是在要求写操作。

    两步：
    1. 有明确的写动作短语才算候选
    2. 但若句子里有强查询标记（多少/哪些/最高…），判为读

    实测教训：只看关键词命中会让「退款金额最多的订单」被当成写操作，
    导致有权限的用户被拒。宁可漏判（走正常流程），不要误伤。
    """
    t = (text or "").strip()
    if not t:
        return False
    if not any(p in t for p in WRITE_PHRASES):
        return False
    # 查询标记优先：如「发货最多的快递公司」是查询
    if any(m in t for m in READ_MARKERS):
        return False
    return True


def _try_cache(sid, text, db_hint, user, t0):
    """尝试命中查询缓存。命中返回回复 dict，未命中返回 None。

    命中后直接执行存下来的 SQL，跳过 LLM 决策 + 选表 + 生成，
    实测可省 6~7 秒。执行失败则标记该模式失效，返回 None 让流程继续走 LLM。
    """
    if not text:
        return None
    try:
        pat, how = CACHE.lookup(text, db_hint, scope=(user or {}).get("role"),
                                catalog_dir=opaths.CATALOG_DIR)
    except Exception:  # noqa: BLE001  缓存不能影响主流程
        return None
    if not pat:
        return None

    # db 必须来自 pattern。以前这里写死 "or excel_import"，
    # 老数据缺 db 时会静默查到错误的库——这种错不会报错，只会给出别的库的数据。
    db = (pat.get("db") or "").strip()
    sql = pat.get("sql_text") or ""
    if not db or not sql:
        return None

    # 直接执行存下来的 SQL（仍然过 nl2s 的 guard，安全不放松）
    try:
        from plugins.nl2s import guard as nlguard
        gsql, err = nlguard.guard_sql(sql, 100)
    except Exception:  # noqa: BLE001
        gsql, err = sql, None
    if err:
        CACHE.invalidate(pat["id"], err)
        return None

    t1 = time.time()
    # 复用 nl2s 的执行层，而不是自己拼一套。
    # 之前这里直接 core.make_engine + execute，少了三样东西：
    #   1. SET SESSION TRANSACTION READ ONLY（只读保护）
    #   2. json_safe() 的完整序列化（Decimal/date/bytes/dict）
    #   3. 连接池复用（pool_pre_ping / pool_recycle）
    rows, cols, ex_err = None, None, None
    try:
        from plugins.nl2s import db as nldb
        rows, cols, ex_err = nldb.execute(gsql, db, 100)
    except Exception as e:  # noqa: BLE001
        ex_err = "%s: %s" % (type(e).__name__, e)

    elapsed_ms = int((time.time() - t1) * 1000)
    total_ms = int((time.time() - t0) * 1000)
    saved_ms = max(0, 7000 - total_ms)   # 走 LLM 的经验中位数约 7s

    if ex_err:
        # SQL 失效：标记 stale，本次回退到 LLM
        CACHE.record_hit(pat, (user or {}).get("id"), False, 0, how)
        CACHE.invalidate(pat["id"], ex_err)
        return None

    CACHE.record_hit(pat, (user or {}).get("id"), True, saved_ms, how)

    # 格式化结果：用和正常路径一致的表格渲染，不要一个地方表格一个地方 JSON。
    # 之前这里直接 dump JSON，用户看到两种完全不同的格式（实测体验割裂）。
    preview = rows[:20] if rows else []
    try:
        from orchestrator import render as rendermod
        body = rendermod.render_table(rows or [], cols)
    except Exception:  # noqa: BLE001
        body = "```json\n%s\n```" % json.dumps(
            preview, ensure_ascii=False, default=_json_serial, indent=2)
    answer = ("共 **%d** 行，耗时 **%dms**。_（缓存命中，跳过 LLM）_\n\n%s"
              % (len(rows or []), elapsed_ms, body))

    STORE.add_message(sid, "assistant", answer,
                      {"plugin": pat.get("plugin") or "nl2s",
                       "cache_hit": True, "matched_by": how,
                       "pattern_id": pat["id"], "row_count": len(rows or []),
                       "total_ms": total_ms, "saved_ms": saved_ms,
                       "llm_hops": 0})
    STORE.add_audit(sid, "cache", "cache_hit", {"question": text}, True,
                    "命中 pattern#%s (%s)" % (pat["id"], how), total_ms)
    STORE.log_usage(user, sid, "cache", "cache:" + how, text, True, "",
                    total_ms, 0, 0)
    return {"ok": True, "answer": answer, "cache_hit": True,
            "matched_by": how, "rows": preview, "row_count": len(rows or []),
            "saved_ms": saved_ms}


def _harvest_health_warning():
    """采集健康检查：失败率高时打印警告。

    为什么需要：监控页面要人主动看，但采集静默失败恰恰是"没人会发现"的问题。
    所以失败时同时：
      1. 写 harvest_log（可查）
      2. stderr 打警告（进日志）
      3. 接口返回 health 状态（可接告警系统）
    """
    try:
        st = STORE.harvest_stats(1)
    except Exception:  # noqa: BLE001
        return None
    if st["fail"] > 0:
        msg = ("[采集告警] 最近 24h 有 %d 次采集失败（成功率 %.1f%%）。"
               "详情: GET /api/kb/harvest") % (st["fail"], st["success_rate"])
        sys.stderr.write(msg + "\n")
        return msg
    return None


DEFAULT_DB = os.environ.get("PLATFORM_DEFAULT_DB") or "excel_import"


def _with_default_db(text):
    """用户没提库名时补一句默认库。

    实测：问「客户都在哪些城市」，主 LLM 会反问「请提供数据库名」而不是直接查。
    平台只有一两个业务库，默认库应该是配置，不该让用户每次都说。
    """
    t = text or ""
    if "库" in t or DEFAULT_DB in t:
        return t
    return "%s（默认库：%s）" % (t, DEFAULT_DB)


# 待澄清的候选：sid -> {q, options, ts}
# 进程内存储，重启丢失；丢了就当成新问题重来，不会给错答案。
CLARIFY = {}
CLARIFY_TTL = 600


def _answer_metric(sid, text, db, m, user, t0):
    """执行指标 SQL 并排版。失败返回 None，让上层回退到 LLM。"""
    try:
        from plugins.nl2s import guard as nlguard
        from plugins.nl2s import db as nldb
        from orchestrator import render as rendermod

        sql, err = nlguard.guard_sql(m["sql"], 100)
        if err:
            return None
        rows, cols, ex = nldb.execute(sql, db, 100)
        if ex:
            return None

        data = {"rows": rows, "columns": cols, "sql": sql,
                "table_used": [m.get("base") or ""], "row_count": len(rows),
                "path": "metric", "metric": m["metric"], "metric_name": m["name"]}
        env = {"ok": True, "data": data,
               "meta": {"plugin": "nl2s", "version": "metric", "elapsed_ms": 0}}
        answer = rendermod.build_answer(text, "nl2s", env)

        # 把口径贴出来：用户看得见「这个数是怎么算的」，这是语义层的价值所在
        cond = []
        if m.get("filters"):
            cond += ["%s=%s" % (f["dim"], f["value"]) for f in m["filters"]]
        if m.get("time"):
            cond.append(m["time"])
        answer += ("\n\n_口径：**%s**（`%s`）%s%s_" % (
            m["name"], m["metric"],
            "；单位：" + m["unit"] if m.get("unit") else "",
            "；筛选：" + "、".join(cond) if cond else ""))

        elapsed = int((time.time() - t0) * 1000)
        STORE.add_message(sid, "assistant", answer,
                          {"plugin": "nl2s", "path": "metric", "db": db,
                           "metric": m["metric"], "sql": sql,
                           "row_count": len(rows), "llm_hops": 0,
                           "total_ms": elapsed})
        STORE.add_audit(sid, "nl2s", "metric_answer",
                        {"question": text, "db": db, "metric": m["metric"]},
                        True, sql[:200], elapsed)
        STORE.log_usage(user, sid, "nl2s", "metric:" + m["metric"], text, True,
                        "", elapsed, 0, 0)
        return {"ok": True, "answer": answer, "plugin": "nl2s",
                "path": "metric", "metric": m["metric"], "db": db,
                "decision": {"action": "metric", "plugin": "nl2s",
                             "params": {"db": db, "question": text}},
                "envelope": env, "llm_hops": 0, "direct_render": True}
    except Exception:  # noqa: BLE001  指标层任何异常都退回原链路，不影响可用性
        return None


def _clarify_text(options):
    lines = ["这句话有 **%d** 种理解，请回复序号：" % len(options), ""]
    for i, c in enumerate(options, 1):
        r = c["result"]
        lines.append("%d. **%s**（库 `%s`，命中「%s」）"
                     % (i, r["name"], c["db"], r.get("matched") or "?"))
    lines += ["", "直接回 `1` / `2` 即可；也可以换一个更具体的说法。"]
    return "\n".join(lines)


def _remember_clarify(sid, question, options):
    now = time.time()
    for k in [k for k, v in list(CLARIFY.items()) if now - v["ts"] > CLARIFY_TTL]:
        CLARIFY.pop(k, None)
    CLARIFY[sid] = {"q": question, "options": options, "ts": now}


def _take_clarify(sid, text):
    """用户回了序号就取出原问题和选项；否则当作新问题，旧候选作废。"""
    st = CLARIFY.get(sid)
    if not st:
        return None
    if time.time() - st["ts"] > CLARIFY_TTL:
        CLARIFY.pop(sid, None)
        return None
    m = re.match(r"^(?:选|第)?\s*([1-9])\s*(?:个|项|号)?$", (text or "").strip())
    if not m:
        CLARIFY.pop(sid, None)
        return None
    idx = int(m.group(1)) - 1
    if idx < 0 or idx >= len(st["options"]):
        return None
    CLARIFY.pop(sid, None)
    return st["q"], st["options"][idx]


def _try_metric(sid, text, user, t0):
    """指标快路径：唯一答案直接出数；多个候选就摆给用户选。

    为什么不让代码替用户选：不同库里的同义词可能指向不同指标
    （「工单量」在售后库是工单，在订单库会因「单量」命中订单量）。
    猜错的代价是一个看起来对的错数字；让用户点一下的代价是一句话。
    """
    try:
        from plugins.nl2s import metrics as metricmod
        if "nl2s" not in rbacmod.allowed_plugins((user or {}).get("role")):
            return None
        cands = metricmod.candidates(text)
        if not cands:
            return None

        if len(cands) > 1:
            _remember_clarify(sid, text, cands)
            answer = _clarify_text(cands)
            elapsed = int((time.time() - t0) * 1000)
            STORE.add_message(sid, "assistant", answer,
                              {"path": "clarify", "llm_hops": 0,
                               "candidates": ["%s:%s" % (c["db"], c["result"]["metric"])
                                              for c in cands]})
            STORE.add_audit(sid, "nl2s", "clarify", {"question": text}, True,
                            "候选 %d 个" % len(cands), elapsed)
            return {"ok": True, "answer": answer, "needs_clarify": True,
                    "path": "clarify", "llm_hops": 0,
                    "options": [{"db": c["db"], "metric": c["result"]["metric"],
                                 "name": c["result"]["name"]} for c in cands]}

        c = cands[0]
        return _answer_metric(sid, text, c["db"], c["result"], user, t0)
    except Exception:  # noqa: BLE001
        return None


def handle_chat(sid, text, user=None):
    """核心：一条用户消息 → 权限裁剪 → 调度 → 回复。"""
    t0 = time.time()
    user = user or {}
    role = user.get("role") or "cs"
    STORE.add_message(sid, "user", text)

    # 0. 角色权限：先算出这个角色能看哪些插件
    allowed = rbacmod.allowed_plugins(role)
    if not allowed:
        msg = "当前角色（%s）没有可用的插件。" % role
        STORE.add_message(sid, "assistant", msg, {})
        return {"ok": False, "answer": msg}

    # 0.5 写意图预判：没有 dml 权限的角色，若明显在要求写操作，直接拒绝。
    #     为什么需要这层：LLM 看不到 dml 时会自己编一段回答（实测：
    #     "系统检测到潜在的安全风险…"），既不准确也不可追踪。
    #     这里用确定性规则先判，给出明确的"你没权限"，并留审计。
    if "dml" not in allowed and _looks_like_write(text):
        msg = ("这个请求需要**修改数据库**，但你的角色（%s）没有写权限。\n\n"
               "可用的能力：%s\n\n需要改数据请联系有权限的同事，或找管理员开通。"
               % (rbacmod.ROLE_LABEL.get(role, role),
                  "、".join(allowed)))
        STORE.add_message(sid, "assistant", msg,
                          {"denied": True, "reason": "no_write_permission",
                           "plugins": allowed})
        STORE.add_audit(sid, "-", "denied_write", {"text": text}, False,
                        "角色 %s 无写权限" % role, int((time.time() - t0) * 1000))
        STORE.log_usage(user, sid, "-", "denied:write", text, False,
                        "PERMISSION_DENIED", int((time.time() - t0) * 1000))
        return {"ok": False, "answer": msg, "denied": True,
                "reason": "no_write_permission"}

    # 0.6 会话上下文：追问要结合上文改写，否则「那广州呢」脱离上下文无法理解。
    #     注意：改写只影响发给 LLM 的文本，不影响缓存匹配（缓存用原话）。
    history_msgs = STORE.list_messages(sid, limit=20)
    ctx_history = ctxmod.build_history(history_msgs)
    llm_text = ctxmod.rewrite_followup(text, history_msgs)
    is_followup = (llm_text != text)

    # 0.65 上一次是歧义澄清，用户回了序号 -> 按他选的库和指标重新回答
    picked = _take_clarify(sid, text)
    if picked:
        q0, c = picked
        r = _answer_metric(sid, q0, c["db"], c["result"], user, t0)
        if r is not None:
            return r

    # 0.7 指标快路径：确定性、零 LLM，必须排在缓存前面。
    #     踩过的坑：修复跨库歧义之前，一条被 LLM 答错的「工单量」已经被采集进缓存，
    #     缓存又排在指标前面，于是继续返回错数字（16）。语义层比历史缓存可信。
    want_analysis = analysismod.needs_analysis(text)
    if not is_followup and not want_analysis:
        m = _try_metric(sid, text, user, t0)
        if m is not None:
            return m

    # 0.8 查询缓存：命中则跳过 LLM 全链路（约 7s -> 数百 ms）
    # 三种情况不进缓存：
    #   1. 追问   —— 依赖上文，单看这句话匹配不到正确的 pattern
    #   2. 要分析 —— 缓存只有原始数据，给不了分析
    #   3. 多轮会话中（有历史时，缓存返回的 JSON 格式和追问体验不一致）
    if not is_followup and not want_analysis:
        cached = _try_cache(sid, text, db_hint=None, user=user, t0=t0)
        if cached is not None:
            return cached

    # 1. 主 LLM 决策（只给它有权限的插件）
    try:
        # 不要加 except TypeError 兜底：那会把 orch 内部的真实 bug 吞掉，
        # 静默降级成无权限裁剪的调用（实测踩过，表现为权限失效但无报错）。
        res = orch.handle(_with_default_db(llm_text), timeout_s=120, dry_run=False,
                          allow_retry=True, only_plugins=allowed,
                          history=ctx_history, inproc=True)
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        STORE.add_message(sid, "assistant", "调度出错：%s" % e, {"error": tb[-800:]})
        return {"ok": False, "error": str(e), "answer": "调度出错：%s" % e}

    decision = res.get("decision") or {}
    plugin = decision.get("plugin")
    params = decision.get("params") or {}

    # 1.5 决策波动兜底：明明是数据问题，LLM 却"直接回答"了（实测偶发）。
    #     这会让查询走不到插件，也就永远采集不进知识库。重试一次。
    if (not plugin) and _looks_like_data_query(text) and "nl2s" in allowed:
        try:
            res2 = orch.handle(_with_default_db(text), timeout_s=120, dry_run=False,
                               allow_retry=True, only_plugins=allowed,
                               inproc=True)
            d2 = res2.get("decision") or {}
            if d2.get("plugin"):
                res = res2
                decision = d2
                plugin = d2.get("plugin")
                params = d2.get("params") or {}
        except Exception:  # noqa: BLE001  兜底失败就用原结果
            pass

    elapsed = int((time.time() - t0) * 1000)

    # 2. 越权兜底：就算 LLM 选了不该用的插件，也拦住
    if plugin and not rbacmod.can_use_plugin(role, plugin):
        msg = ("你没有权限使用 `%s` 插件（当前角色：%s）。\n\n可用的有：%s"
               % (plugin, rbacmod.ROLE_LABEL.get(role, role),
                  "、".join(allowed)))
        STORE.add_message(sid, "assistant", msg, {"denied": True, "plugin": plugin})
        STORE.log_usage(user, sid, plugin, "denied", text, False, "PERMISSION_DENIED", elapsed)
        return {"ok": False, "answer": msg, "denied": True}

    # 3. 写操作 → 模板级权限 + 人工确认
    if plugin and GATE.needs_confirm(plugin):
        task = (params.get("params") or {}).get("task") or params.get("task") or ""
        if not rbacmod.can_run_task(role, task):
            msg = ("你的角色不能执行写操作 `%s`。\n\n可执行的写操作：%s"
                   % (task, "、".join(rbacmod.ROLE_TASKS.get(role) or []) or "无"))
            STORE.add_message(sid, "assistant", msg,
                              {"denied": True, "task": task})
            STORE.log_usage(user, sid, plugin, "denied:" + str(task), text, False,
                            "TASK_FORBIDDEN", elapsed)
            return {"ok": False, "answer": msg, "denied": True}
        preview = _preview_write(plugin, params)
        p = GATE.put(sid, plugin, text, params, preview)
        msg = ("这个操作会**修改数据库**，需要你确认后才会执行。\n\n"
               "- 操作：`%s`\n- 参数：`%s`\n" % (plugin, json.dumps(params, ensure_ascii=False)))
        if preview and preview.get("would_affect") is not None:
            msg += "- 影响行数：**%s**\n" % preview.get("would_affect")
        msg += "\n确认无误请点「确认执行」，或点「取消」。"
        STORE.add_message(sid, "assistant", msg,
                          {"pending_id": p["id"], "plugin": plugin,
                           "params": params, "preview": preview,
                           "needs_confirm": True})
        STORE.add_audit(sid, plugin, "require_confirm", params, True,
                        "待人工确认", elapsed)
        STORE.log_usage(user, sid, plugin, _intent_of(plugin, params, text),
                        text, True, "", elapsed, res.get("llm_hops") or 0)
        return {"ok": True, "needs_confirm": True, "pending": p, "answer": msg}

    # 4. 只读操作 → 直接返回
    answer = res.get("answer") or ""
    STORE.add_message(sid, "assistant", answer,
                      {"plugin": plugin, "decision": decision,
                       "envelope": res.get("envelope"),
                       "trace": res.get("trace").rows if res.get("trace") else [],
                       "llm_hops": res.get("llm_hops"),
                       "direct_render": res.get("direct_render"),
                       "analysed": res.get("analysed"),
                       "total_ms": elapsed})
    err_code = ""
    env = res.get("envelope") or {}
    if not env.get("ok", True):
        err_code = (env.get("error") or {}).get("code") or ""
    STORE.add_audit(sid, plugin or "-", "read", params, True, answer[:200], elapsed)
    STORE.log_usage(user, sid, plugin, _intent_of(plugin, params, text), text,
                    bool(env.get("ok", True)), err_code, elapsed,
                    res.get("llm_hops") or 0,
                    (env.get("meta") or {}).get("prompt_chars") or 0)

    # 自动采集：成功的 nl2s 查询入知识库（verified=0，等人工确认或高频自动转正）
    # 用 raw_envelope 而不是 envelope：后者是精简版，sql 字段被压成 "<str>"，
    # 采集会被拒绝（之前的 bug：看起来"加了校验"，其实真 SQL 根本到不了）。
    raw = res.get("raw_envelope") or res.get("envelope") or {}
    _harvest_if_good(plugin, params, text, raw, user, sid=sid)

    return {"ok": True, "answer": answer, "plugin": plugin,
            "decision": decision, "envelope": res.get("envelope")}


# 采集失败原因（用于监控）。每个 return 分支都必须带一个原因，
# 否则失败是静默的——之前就是这样漏掉了 "brief envelope 导致 sql=<str>" 这个 bug。
HARVEST_SKIP = {
    "not_nl2s": "不是 nl2s，本来就不采集",
    "exec_failed": "查询本身失败了",
    "no_sql": "插件没返回 sql 字段",
    "no_db": "没有 db 参数",
    "placeholder": "拿到的是简报占位符（<str>），说明用的是 brief envelope",
    "not_select": "sql 不含 SELECT",
    "guard_failed": "没过安全校验",
    "exception": "采集过程抛异常",
    "duplicate": "已存在同问题或同 SQL（正常，不算失败）",
}


def _harvest_if_good(plugin, params, question, env, user, sid=None):
    """nl2s 查询成功后，把 (问题, SQL) 存进知识库。

    每次调用都会记录结果（成功/跳过/失败 + 原因），供监控用。
    之前这里全是裸 return，静默失败根本看不出来。
    """
    t0 = time.time()

    def done(status, reason, detail="", pattern_id=None):
        try:
            STORE.log_harvest(sid, plugin, question, status, reason, detail,
                              pattern_id, int((time.time() - t0) * 1000))
        except Exception:  # noqa: BLE001  监控不能影响主流程
            pass
        # 失败立刻打 stderr，进服务日志，不用等人去看页面
        if status == "fail":
            sys.stderr.write("[采集失败] reason=%s question=%r detail=%s\n"
                             % (reason, (question or "")[:60], detail[:120]))

    if plugin != "nl2s":
        return done("skip", "not_nl2s")
    if not (env or {}).get("ok"):
        return done("skip", "exec_failed")

    data = env.get("data") or {}
    sql_text = data.get("sql") or ""
    db = (params or {}).get("db") or ""

    if not sql_text:
        return done("fail", "no_sql", "data 里没有 sql 字段")
    if not db:
        return done("fail", "no_db")
    if not isinstance(sql_text, str) or sql_text.startswith("<"):
        return done("fail", "placeholder",
                    "拿到 %r —— 说明调用方传的是 brief envelope 而不是 raw" % sql_text[:40])
    if "SELECT" not in sql_text.upper():
        return done("fail", "not_select", sql_text[:80])

    try:
        from plugins.nl2s import guard as nlguard
        checked, err = nlguard.guard_sql(sql_text, 100)
    except Exception as e:  # noqa: BLE001
        return done("fail", "exception", "%s: %s" % (type(e).__name__, e))

    if err:
        return done("fail", "guard_failed", str(err))
    if not checked or checked.startswith("<"):
        return done("fail", "guard_failed", "guard 返回了占位符")

    try:
        pid = CACHE.harvest(question, db, checked, plugin="nl2s", verified=False,
                            creator=(user or {}).get("id") or "",
                            data_version=qcache.data_version(opaths.CATALOG_DIR, db),
                            scope=(user or {}).get("role") or "")
    except Exception as e:  # noqa: BLE001
        return done("fail", "exception", "%s: %s" % (type(e).__name__, e))

    if pid is None:
        return done("fail", "exception", "harvest 返回 None")
    return done("ok", "stored", "pattern #%s" % pid, pattern_id=pid)


DATA_QUERY_MARKERS = (
    "多少", "几个", "哪些", "哪个", "什么", "多少条", "平均",
    "最高", "最低", "最多", "最少", "总计", "总和", "合计", "排行", "排名",
    "统计", "占比", "分布", "趋势", "对比",
)


def _looks_like_data_query(text):
    """判断是不是在问数据（该走 nl2s）。

    用途：LLM 偶发"直接回答"不调工具时的兜底重试判据（实测确实会偶发）。
    """
    t = (text or "").strip()
    if not t or _looks_like_write(t):
        return False
    # 问能力/闲聊的，不算数据查询
    for k in ("你能做什么", "你能干什么", "你是谁", "怎么用", "帮助", "介绍一下"):
        if k in t:
            return False
    return any(m in t for m in DATA_QUERY_MARKERS)


def _kb_candidates(days=30):
    """知识库候选：高频但还没沉淀进知识库的问题。

    这是"高频沉淀"真正落地的地方——不是让老板手动点按钮，
    而是系统自己算出"这个话题重复了 N 次，值得沉淀"。
    """
    out = []
    try:
        top = STORE.top_questions(days, limit=40)
        for q in top:
            question = q.get("question") or ""
            norm = qcache.normalize(question)
            if not norm:
                continue
            # 只在查询类问题上做沉淀建议；写操作不走缓存
            if _looks_like_write(question):
                continue
            # 已经能被现有模式（精确或模糊）命中的，不算候选
            pat, _how = CACHE.lookup(question, None)
            if pat:
                continue
            if (q.get("n") or 0) < 2:
                continue          # 只出现一次的不值得沉淀
            out.append({
                "question": question,
                "count": q.get("n"),
                "ok": q.get("ok"),
                "avg_ms": int(q.get("avg_ms") or 0),
                "suggest": "高频 %d 次，沉淀后可跳过 LLM（约省 7s/次）" % (q.get("n") or 0),
            })
    except Exception:  # noqa: BLE001
        pass
    return out[:20]


def _find_sql_for_question(question):
    """从 audit 里找这个问题最近一次成功生成的 SQL。"""
    try:
        rows = STORE.list_audit(200)
        norm = qcache.normalize(question)
        for r in rows:
            try:
                p = json.loads(r.get("params") or "{}")
            except Exception:  # noqa: BLE001
                continue
            if p.get("question") and qcache.normalize(p["question"]) == norm:
                return None      # audit 里没存 SQL，只有 question
        return None
    except Exception:  # noqa: BLE001
        return None


def do_confirm(pid, sid=None, user=None):
    """人工确认后真正执行写操作。

    权限在这里再校验一次：能走到确认卡片，不代表有权点「确认」。
    校验不通过时**不 pop**，待确认项留在队列里，别人仍可处理。
    """
    p = GATE.get(pid)
    if not p:
        return {"ok": False, "error": "待确认请求不存在或已过期"}
    task = (((p.get("params") or {}).get("params") or {}).get("task")
            or (p.get("params") or {}).get("task") or "")
    if user is not None and not rbacmod.can_run_task((user or {}).get("role"), task):
        return {"ok": False, "denied": True,
                "error": "你的角色（%s）不能执行写操作 `%s`"
                         % (rbacmod.ROLE_LABEL.get((user or {}).get("role"), "?"), task)}
    p = GATE.pop(pid)
    if not p:
        return {"ok": False, "error": "待确认请求不存在或已过期"}
    t0 = time.time()
    try:
        rec = orch._find_record(opaths.PLUGINS_ROOT, p["plugin"])
        if rec is None:
            return {"ok": False, "error": "插件不可用"}
        params = dict(p["params"])
        params["dry_run"] = False          # 人工确认后才是真写
        env, info = odispatch.run(rec, params, timeout_s=120,
                                  plugins_root=opaths.PLUGINS_ROOT)
        ok = bool(env.get("ok"))
        if ok:
            d = env.get("data") or {}
            answer = ("已执行 `%s`，影响 **%s** 行。\n\n```json\n%s\n```"
                      % (p["plugin"], d.get("affected"),
                         json.dumps({k: d.get(k) for k in ("task", "affected", "table")},
                                    ensure_ascii=False, indent=2)))
        else:
            err = env.get("error") or {}
            answer = ("执行失败：`%s`\n\n%s\n\n提示：%s"
                      % (err.get("code"), err.get("message"), err.get("hint", "")))
        STORE.add_message(p["session_id"], "assistant", answer,
                          {"confirmed": True, "plugin": p["plugin"],
                           "envelope": env, "dispatch": info})
        STORE.add_audit(p["session_id"], p["plugin"], "write_confirmed",
                        p["params"], ok,
                        json.dumps(env.get("data") or env.get("error"), ensure_ascii=False)[:500],
                        int((time.time() - t0) * 1000))
        err = "" if ok else ((env.get("error") or {}).get("code") or "")
        STORE.log_usage(user or {"id": "u_confirm", "role": "ops", "dept": "写操作"},
                        p["session_id"], p["plugin"],
                        "write:" + str((p["params"].get("params") or {}).get("task") or ""),
                        p.get("question") or "", ok, err,
                        int((time.time() - t0) * 1000))
        return {"ok": ok, "answer": answer, "envelope": env}
    except Exception as e:  # noqa: BLE001
        STORE.add_audit(p["session_id"], p["plugin"], "write_confirmed",
                        p["params"], False, str(e)[:500],
                        int((time.time() - t0) * 1000))
        return {"ok": False, "error": str(e)}


def do_cancel(pid, user=None):
    p = GATE.get(pid)
    if not p:
        return {"ok": False, "error": "待确认请求不存在或已过期"}
    task = (((p.get("params") or {}).get("params") or {}).get("task")
            or (p.get("params") or {}).get("task") or "")
    if user is not None and not rbacmod.can_run_task((user or {}).get("role"), task):
        return {"ok": False, "denied": True,
                "error": "你的角色无权处理写操作 `%s`" % task}
    p = GATE.pop(pid)
    if not p:
        return {"ok": False, "error": "待确认请求不存在或已过期"}
    STORE.add_message(p["session_id"], "assistant", "已取消这次写操作，数据库未改动。",
                      {"cancelled": True})
    STORE.add_audit(p["session_id"], p["plugin"], "write_cancelled",
                    p["params"], True, "用户取消", 0)
    return {"ok": True}


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentPlatform/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False, default=_json_serial).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # ---------------- 身份：只认服务端会话，不认请求体 ----------------
    def _current_user(self):
        raw = self.headers.get("Cookie") or ""
        token = ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == authmod.COOKIE_NAME:
                token = v.strip()
                break
        return STORE.get_web_session(token) if token else None

    def _require_user(self):
        u = self._current_user()
        if not u:
            self._send_json({"ok": False, "error": "未登录或会话已过期",
                             "login_required": True}, 401)
            return None
        return u

    def _can_access_session(self, sid, user):
        """会话归属校验。升级前的老会话没有 user_id，只允许 boss 查看。"""
        owner = STORE.session_owner(sid)
        if owner is None:
            return (user or {}).get("role") == "boss"
        return owner == (user or {}).get("id")

    @staticmethod
    def _allowed_page(user, path):
        """页面级权限。前端藏导航只是体验，接口必须自己拦。"""
        rules = (("/api/kb/", "kb"), ("/api/audit", "audit"),
                 ("/api/stats/", "dashboard"), ("/api/saved", "saved"))
        for pref, page in rules:
            if path.startswith(pref):
                return page in rbacmod.allowed_pages((user or {}).get("role"))
        return True

    # ---------------- GET ----------------
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        try:
            if path == "/":
                return self._send_html(_load_index())
            if path == "/api/health":
                mans, probs = oreg.load(opaths.PLUGINS_ROOT)
                return self._send_json({"ok": True, "plugins": sorted(mans),
                                        "problems": probs,
                                        "write_plugins": sorted(gatemod.WRITE_PLUGINS)})
            # 登录页需要账号列表，只给展示字段；其余接口一律要求会话
            if path == "/api/users":
                return self._send_json({"users": STORE.list_users()})
            user = self._require_user()
            if not user:
                return
            if not self._allowed_page(user, path):
                return self._send_json({"ok": False, "error": "当前角色无权访问该页面"}, 403)
            if path == "/api/sessions":
                # boss 可看全部（审计视角），其他角色只看自己的
                return self._send_json({"sessions": STORE.list_sessions(
                    user_id=None if user.get("role") == "boss" else user["id"])})
            if path.startswith("/api/sessions/"):
                sid = path.rsplit("/", 1)[-1]
                if not self._can_access_session(sid, user):
                    return self._send_json({"ok": False, "error": "无权访问该会话"}, 403)
                msgs = STORE.list_messages(sid)
                return self._send_json({"session_id": sid, "messages": msgs})
            if path == "/api/pending":
                sid = (qs.get("session_id") or [None])[0]
                # 必须带会话且归属正确，否则返回空（不泄露别人有没有待确认）
                if not sid or not self._can_access_session(sid, user):
                    return self._send_json({"pending": []})
                return self._send_json({"pending": GATE.list(sid)})
            if path == "/api/audit":
                return self._send_json({"audit": STORE.list_audit()})
            if path == "/api/role":
                # 角色来自会话，不再接受 ?user= 指定
                return self._send_json({"user": user,
                                        "perm": rbacmod.view(user.get("role"))})
            if path == "/api/stats/summary":
                days = int((qs.get("days") or ["30"])[0])
                return self._send_json(STORE.usage_summary(days))
            if path == "/api/stats/questions":
                days = int((qs.get("days") or ["30"])[0])
                return self._send_json({"items": STORE.top_questions(days)})
            if path == "/api/stats/failures":
                days = int((qs.get("days") or ["30"])[0])
                return self._send_json({"items": STORE.failure_breakdown(days)})
            if path == "/api/stats/intents":
                days = int((qs.get("days") or ["30"])[0])
                return self._send_json({"items": STORE.intent_hotspots(days)})
            if path == "/api/audit/writes":
                return self._send_json({"items": STORE.write_audit()})
            if path == "/api/saved":
                return self._send_json({"items": STORE.list_saved_queries()})
            if path == "/api/kb/patterns":
                db = (qs.get("db") or [None])[0]
                return self._send_json({"items": STORE.top_patterns(30),
                                        "db": db})
            if path == "/api/kb/stats":
                days = int((qs.get("days") or ["30"])[0])
                return self._send_json(STORE.cache_stats(days))
            if path == "/api/kb/lookup":
                q = (qs.get("q") or [""])[0]
                pat, how = CACHE.lookup(q, None)
                return self._send_json({"hit": bool(pat), "matched_by": how,
                                        "pattern": pat})
            if path == "/api/kb/candidates":
                days = int((qs.get("days") or ["30"])[0])
                return self._send_json({"items": _kb_candidates(days)})
            if path == "/api/kb/harvest":
                days = int((qs.get("days") or ["7"])[0])
                return self._send_json(STORE.harvest_stats(days))
            return self._send_json({"ok": False, "error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            return self._send_json({"ok": False, "error": str(e),
                                    "trace": traceback.format_exc()[-800:]}, 500)

    # ---------------- POST ----------------
    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        body = self._body()
        try:
            # ---- 公开路由：登录 / 登出 ----
            if path == "/api/login":
                uid = (body.get("user_id") or body.get("user") or "").strip()
                pwd = body.get("password") or ""
                u2 = STORE.verify_login(uid, pwd)
                if not u2:
                    STORE.add_audit(None, "-", "login_failed", {"user_id": uid},
                                    False, "账号或口令错误", 0)
                    return self._send_json({"ok": False, "error": "账号或口令错误"}, 401)
                token = STORE.create_web_session(u2["id"])
                STORE.add_audit(None, "-", "login", {"user_id": u2["id"]}, True,
                                "角色 %s" % u2.get("role"), 0)
                return self._send_json(
                    {"ok": True, "user": u2, "perm": rbacmod.view(u2.get("role"))},
                    headers=[("Set-Cookie", authmod.cookie_header(token))])
            if path == "/api/logout":
                raw = self.headers.get("Cookie") or ""
                for part in raw.split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == authmod.COOKIE_NAME:
                        STORE.delete_web_session(v.strip())
                return self._send_json({"ok": True},
                                       headers=[("Set-Cookie", authmod.clear_cookie_header())])

            user = self._require_user()
            if not user:
                return
            if not self._allowed_page(user, path):
                return self._send_json({"ok": False, "error": "当前角色无权执行该操作"}, 403)

            if path == "/api/sessions":
                sid = STORE.create_session(body.get("title") or "", user_id=user["id"])
                return self._send_json({"ok": True, "session_id": sid})
            if path == "/api/chat":
                sid = body.get("session_id")
                text = (body.get("text") or "").strip()
                # 注意：body 里的 user_id 一律忽略，身份只来自会话
                if not text:
                    return self._send_json({"ok": False, "error": "消息为空"}, 400)
                if sid and not self._can_access_session(sid, user):
                    return self._send_json({"ok": False, "error": "无权访问该会话"}, 403)
                if not sid:
                    sid = STORE.create_session(text[:20], user_id=user["id"])
                out = handle_chat(sid, text, user=user)
                out["session_id"] = sid
                return self._send_json(out)
            if path == "/api/kb/promote":
                # 手动沉淀：从某个高频问题找到它的 SQL，写进知识库并置 verified
                q = body.get("question") or ""
                db = body.get("db") or "excel_import"
                sql_text = body.get("sql") or ""
                if not sql_text:
                    # 没有现成 SQL：从最近一次成功的 usage 里找

                    sql_text = _find_sql_for_question(q)
                if not sql_text:
                    return self._send_json(
                        {"ok": False, "error": "找不到对应的 SQL，请先执行一次"}, 400)
                pid = CACHE.harvest(q, db, sql_text, verified=True,
                                    creator=user.get("id") or "",
                                    data_version=qcache.data_version(opaths.CATALOG_DIR, db),
                                    scope=user.get("role") or "")
                return self._send_json({"ok": True, "pattern_id": pid})
            if path == "/api/saved":
                qid = STORE.add_saved_query(
                    body.get("title") or "未命名", body.get("db") or "",
                    body.get("sql") or "", body.get("question") or "",
                    user.get("id") or "")
                return self._send_json({"ok": True, "id": qid})
            if path.startswith("/api/confirm/"):
                pid = path.rsplit("/", 1)[-1]
                return self._send_json(do_confirm(pid, user=user))
            if path.startswith("/api/cancel/"):
                pid = path.rsplit("/", 1)[-1]
                return self._send_json(do_cancel(pid, user=user))
            return self._send_json({"ok": False, "error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            return self._send_json({"ok": False, "error": str(e),
                                    "trace": traceback.format_exc()[-800:]}, 500)

    # ---------------- DELETE ----------------
    def do_DELETE(self):
        u = urlparse(self.path)
        user = self._require_user()
        if not user:
            return
        if not self._allowed_page(user, u.path):
            return self._send_json({"ok": False, "error": "当前角色无权执行该操作"}, 403)
        if u.path.startswith("/api/kb/patterns/"):
            pid = u.path.rsplit("/", 1)[-1]
            STORE.delete_pattern(pid)
            return self._send_json({"ok": True})
        if u.path.startswith("/api/saved/"):
            qid = u.path.rsplit("/", 1)[-1]
            STORE.delete_saved_query(qid)
            return self._send_json({"ok": True})
        if u.path.startswith("/api/sessions/"):
            sid = u.path.rsplit("/", 1)[-1]
            if not self._can_access_session(sid, user):
                return self._send_json({"ok": False, "error": "无权删除该会话"}, 403)
            STORE.delete_session(sid)
            return self._send_json({"ok": True})
        return self._send_json({"ok": False, "error": "not found"}, 404)


def _load_index():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "<!doctype html><meta charset=utf-8><h1>index.html 缺失</h1>"


INDEX_HTML = ""  # 启动时加载，改 html 不用重启逻辑


def main():
    port = int(os.environ.get("PLATFORM_PORT") or 8800)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    print("=" * 60)
    print("agent 调度平台")
    print("=" * 60)
    print("  地址: http://127.0.0.1:%d" % port)
    print("  插件: %s" % ", ".join(sorted(oreg.load(opaths.PLUGINS_ROOT)[0])))
    print("  写操作需人工确认: %s" % ", ".join(sorted(gatemod.WRITE_PLUGINS)))
    print("  数据: %s" % os.path.join(DATA_DIR, "platform.db"))
    st = STORE.harvest_stats(1)
    print("  采集健康: 成功率 %.1f%%（近 24h 失败 %d 次）"
          % (st["success_rate"], st["fail"]))
    if st["fail"] > 0:
        print("  ⚠ 有采集失败，去 /api/kb/harvest 或「采集监控」页排查")
    print("  按 Ctrl+C 停止")
    print()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()