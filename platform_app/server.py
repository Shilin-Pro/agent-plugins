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
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from orchestrator import main as orch  # noqa: E402
from orchestrator import registry as oreg  # noqa: E402
from orchestrator import paths as opaths  # noqa: E402
from orchestrator import dispatch as odispatch  # noqa: E402
from orchestrator import llm as ollm  # noqa: E402
from platform_app import gate as gatemod  # noqa: E402
from platform_app import rbac as rbacmod  # noqa: E402
from platform_app import auth as authmod  # noqa: E402
from platform_app import qcache  # noqa: E402
from platform_app import analysis as analysismod  # noqa: E402
from platform_app import context as ctxmod  # noqa: E402
from platform_app import store as storemod  # noqa: E402
from platform_app import transcript  # noqa: E402
from platform_app import learning as learnmod  # noqa: E402

# 允许用环境变量把平台库指到别处：迁移期新服务与旧服务共用同一个
# Store 实例，测试/双跑需要一个隔离目录。不设置时行为与原来完全一致。
DATA_DIR = os.environ.get("PLATFORM_DATA_DIR") or os.path.join(ROOT, "data", "platform")
STORE = storemod.Store(os.path.join(DATA_DIR, "platform.db"))
# 闸门落库：待确认项写 confirm_task 表，服务重启不丢（原先只在进程内存里）
GATE = gatemod.Gate(STORE)
CACHE = qcache.QueryCache(STORE)

# ---------------------------------------------------------------- 接入层护栏
# 审计 P0 #3：以前是「同步阻塞 + 无限线程 + 无超时」。
# 三个旋钮都可以按部署环境调，默认值面向"单机 + 内网"。
def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


MAX_BODY_BYTES = max(64 * 1024, _env_int("PLATFORM_MAX_BODY_MB", 2) * 1024 * 1024)

# ---------------------------------------------------------------- Excel 导入
# 上传目录必须是 e2s 允许的根（默认 data/uploads），否则插件会以「越界」拒绝。
# 注意是 agent-plugins/data/uploads，不是 data/platform：DATA_DIR 是平台自己的库。
UPLOAD_ROOT = os.path.join(ROOT, "data", "uploads")
IMPORT_EXTS = (".xlsx", ".xls", ".csv")
MAX_UPLOAD_BYTES = max(1024 * 1024,
                       _env_int("PLATFORM_MAX_UPLOAD_MB", 20) * 1024 * 1024)
IMPORT_TIMEOUT_S = max(60, _env_int("PLATFORM_IMPORT_TIMEOUT", 600))
_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff]{1,64}$")
# 一个批次的目录名。批次 = 一次导入动作，可以把多个文件放进去，
# 再把整个目录交给 e2s —— 这样「一次导入多个」走的就是 e2s 原生的目录批量，
# 而不是前端循环调 N 次（那会建成 N 个库/表集合，语义完全不同）。
_BATCH_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{8}$")
MAX_BATCH_FILES = max(1, _env_int("PLATFORM_MAX_BATCH_FILES", 20))
# 与 e2s 默认上限一致：单文件 50MB、合计 200MB（e2s 还会再查一次）
MAX_BATCH_BYTES = max(1, _env_int("PLATFORM_MAX_BATCH_MB", 200)) * 1024 * 1024


def safe_upload_name(raw):
    """把浏览器给的文件名变成安全的落地文件名。

    - 只取 basename：`../../etc/passwd` 这种不能借文件名穿越
    - 去掉控制字符与 shell/URL 里的敏感符号，保留中文（业务文件名常见「订单明细.xlsx」）
    - 扩展名白名单：e2s 只吃表格，传 .sh/.exe 进来没有意义而且危险
    """
    name = (raw or "").strip().replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f\"'<>|:?*]", "", name).strip(" .")
    if not name:
        raise ValueError("文件名为空")
    ext = os.path.splitext(name)[1].lower()
    if ext not in IMPORT_EXTS:
        raise ValueError("只支持 %s 文件，收到 %r"
                         % ("、".join(IMPORT_EXTS), ext or name))
    if len(name) > 120:
        base = os.path.splitext(name)[0]
        name = base[:120 - len(ext)] + ext
    return name


def new_batch_id(ts=None):
    """一次导入 = 一个批次目录，名字带时间戳便于排查。"""
    return "%s-%s" % (time.strftime("%Y%m%d-%H%M%S",
                                    time.localtime(ts or time.time())),
                      uuid.uuid4().hex[:8])


def batch_dir(batch, create=False):
    """按批次号取目录，顺带做白名单校验（批次号来自前端，不能拿来拼路径）。"""
    b = (batch or "").strip()
    if not _BATCH_RE.match(b):
        raise ValueError("批次号不合法")
    p = os.path.join(UPLOAD_ROOT, b)
    if create:
        os.makedirs(p, exist_ok=True)
    elif not os.path.isdir(p):
        raise ValueError("上传批次不存在（可能已被清理），请重新上传")
    return p


def unique_file_path(dirpath, safe_name):
    """同一批次里重名不覆盖：a.xlsx 已存在就写 a-2.xlsx。"""
    base, ext = os.path.splitext(safe_name)
    cand = os.path.join(dirpath, safe_name)
    i = 2
    while os.path.exists(cand):
        cand = os.path.join(dirpath, "%s-%d%s" % (base, i, ext))
        i += 1
    return cand


def resolve_upload_path(rel):
    """把前端回传的路径限定在 data/uploads 内。

    为什么不能只信前端：确认导入时前端会把上传返回的路径再传回来，
    这一步不校验就等于开了「读本机任意文件并导入数据库」的通道。
    e2s 自己也有 realpath 校验，这里是第二道闸——
    两道闸都在，才敢让 boss 一个人点按钮就把文件灌进库。
    """
    raw = (rel or "").strip()
    if not raw:
        raise ValueError("缺少文件路径")
    p = raw if os.path.isabs(raw) else os.path.join(ROOT, raw)
    real = os.path.realpath(p)
    root = os.path.realpath(UPLOAD_ROOT)
    if real != root and not real.startswith(root + os.sep):
        raise ValueError("文件路径不在 data/uploads 下")
    if not os.path.isfile(real):
        raise ValueError("文件不存在（可能已被清理），请重新上传")
    return real


def rel_upload(real):
    """回传给插件的相对路径（相对 agent-plugins，即 e2s 的 cwd）。"""
    return os.path.relpath(real, ROOT).replace("\\", "/")


REQUEST_TIMEOUT_S = max(10, _env_int("PLATFORM_REQUEST_TIMEOUT", 180))
MAX_WORKERS = max(2, _env_int("PLATFORM_MAX_WORKERS", 32))
# 单条消息字数上限（平台审查：16209 字符的问题会进 1 万 token 的决策 prompt，
# 一次请求就把成本放大 10 倍，也是廉价的成本 DoS 面）。默认 4000 字足够。
MAX_TEXT_CHARS = max(200, _env_int("PLATFORM_MAX_TEXT_CHARS", 4000))
# 进程内模式省 1.3s，但没有崩溃隔离；留一个开关，出问题能立刻回退（审计 C4）。
INPROC = (os.environ.get("PLATFORM_INPROC") or "1").strip().lower() not in (
    "0", "false", "no", "off")

LOGIN = authmod.LoginThrottle()

# 决策兜底重跑的预算：每分钟最多 N 次，避免"每个请求都翻倍成本"。
# 审计 P1 #13：以前无条件重跑一次完整编排（含一次 hop1 决策）。
FALLBACK_BUDGET = max(0, _env_int("PLATFORM_FALLBACK_PER_MIN", 6))
_FALLBACK = {"ts": [], "lock": threading.Lock()}


def _fallback_allowed():
    now = time.time()
    with _FALLBACK["lock"]:
        ts = [t for t in _FALLBACK["ts"] if now - t < 60]
        if len(ts) >= FALLBACK_BUDGET:
            _FALLBACK["ts"] = ts
            return False
        ts.append(now)
        _FALLBACK["ts"] = ts
        return True


def _json_serial(obj):
    """把 datetime/Decimal 等转成可 JSON 的类型。"""
    from datetime import date, datetime
    from decimal import Decimal
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Decimal):
        return float(obj)
    return str(obj)


def _dml_templates():
    """读 dml 的模板清单（只读 registries/tasks.json，不 import 插件内部实现）。

    失败返回 {}，调用方按"无法校验"降级——宁可退回旧行为，也不要因为
    读不到注册表就把所有写操作拒掉。
    """
    try:
        p = os.path.join(opaths.PLUGINS_ROOT, "dml", "registries", "tasks.json")
        with open(p, encoding="utf-8") as f:
            return (json.load(f) or {}).get("tasks") or {}
    except (OSError, ValueError):
        return {}


def _template_error(plugin, params):
    """写操作执行前的确定性校验。返回 (code, 给用户看的话, hint) 或 None。

    只做**不需要连库**就能判定的事：模板不存在、必填参数缺失。
    值域/类型交给插件自己（那里有权威定义），这里不重复实现第二套规则。

    为什么要在生成确认卡片之前拦（2026-11-23 实测事故）：
      用户说「将充电器库存改为100件」，模型编了个不存在的 stock_adjust，
      平台照样弹出「确认执行」按钮；用户点了确认才被告知"未知模板"。
      顺序是反的——确认按钮是问"要不要执行"，不是用来发现"根本执行不了"。
    """
    if plugin != "dml":
        return None
    task = str((params.get("params") or {}).get("task")
               or params.get("task") or "").strip()
    tasks = _dml_templates()
    if not tasks:
        return None                      # 注册表读不到 -> 不拦，交给插件报错
    names = "、".join(sorted(tasks))
    if not task:
        return ("BAD_PARAMS",
                "没有指定要执行哪个写操作模板，所以没有执行任何改动。\n\n"
                "可用的写操作：" + names,
                "说明要做什么（发货/补货/售出/改备注…）")
    if task not in tasks:
        # 必须把"能用什么"直接列出来：模型编模板名时，用户看到清单
        # 才能换个说法重试，而不是对着"未知模板"发呆。
        return ("BAD_PARAMS",
                "没有 " + task + " 这个写操作模板，所以没有执行任何改动。\n\n"
                "可用的写操作：" + names,
                "换个说法描述你要做的事，比如「给商品补货」「把订单发货」")

    spec = tasks.get(task) or {}
    given = params.get("params") or {}
    missing = []
    for name, d in (spec.get("params") or {}).items():
        d = d or {}
        if d.get("required") and not d.get("auto") and name not in given:
            missing.append(name)
    if missing:
        return ("BAD_PARAMS",
                "写操作 " + task + " 缺少必填参数：" + "、".join(missing)
                + "，所以没有执行任何改动。",
                "补齐这些参数后重试")
    return None


def _preview_write(plugin, params):
    """写操作预演。

    dml：默认 dry_run=true 就是预演。
    e2s：dry_run 在分发层会直接短路（不真跑），拿不到任何信息；
         所以真正有用的是 **mode=inspect**——解析文件、给表结构、不写库。
         确认卡片上能看到"要建哪几张表、各多少行"，比一句"影响 N 行"更有用。
    """
    try:
        rec = orch._find_record(opaths.PLUGINS_ROOT, plugin)
        if rec is None:
            return None
        probe = dict(params)
        if plugin == "e2s":
            probe["mode"] = "inspect"
            env, info = odispatch.run(rec, probe, timeout_s=90,
                                      plugins_root=opaths.PLUGINS_ROOT)
            if env.get("ok"):
                d = env.get("data") or {}
                return {"mode": "inspect",
                        "tables": [{"name": t.get("name"), "rows": t.get("rows"),
                                    "cols": t.get("cols")} for t in (d.get("tables") or [])],
                        "failed_files": d.get("failed_files") or [],
                        "skipped_rejected": d.get("skipped_rejected") or []}
            return {"error": env.get("error")}
        probe["dry_run"] = True
        env, info = odispatch.run(rec, probe, timeout_s=60,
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
    "加备注", "加个备注", "加条备注", "备注一下", "追加备注", "添加备注",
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


# 知识库直通：问题带强文档特征词时先试 kb 检索（0 LLM 决策）。
# 实测踩过：hop1 决策对「报销流程是什么」这类制度问题会摇摆（有时直接回答
# 不调工具），前置路由确定性命中，未命中再落回正常调度。
KB_MARKERS = (
    "制度", "流程", "规定", "政策", "标准", "手册", "指南", "办法", "细则",
    "说明文档", "操作说明", "怎么办理", "如何申请", "申请条件", "审批要求",
    "知识库", "文档",
)


def _try_kb_direct(sid, text, user, t0):
    """强文档特征问题 → 直接 kb 检索。命中返回回复 dict，未命中返回 None。"""
    t = (text or "").strip()
    if not t or _looks_like_write(t):
        return None
    if not any(m in t for m in KB_MARKERS):
        return None
    # 直通也是插件调用，必须过和正常调度同一道权限层（BUG-003）。
    # 以后按角色收紧 kb 时，这里不会成为旁路。
    if "kb" not in rbacmod.allowed_plugins((user or {}).get("role")):
        return None
    try:
        from plugins.kb import plugin as kbplugin
        env = kbplugin.run({"mode": "search", "question": t, "top_k": 3},
                           {"timeout_s": 40})
    except Exception:  # noqa: BLE001  直通失败不影响主流程
        return None
    if not (env or {}).get("ok"):
        return None                    # 库空/没命中 → 落回正常调度
    hits = (env.get("data") or {}).get("hits") or []
    if not hits:
        return None

    lines = []
    for h in hits[:3]:
        lines.append("**【%s】**（相关度 %.2f，引用 `%s`）\n\n%s"
                     % (h["title"], h["score"], h["ref"], h["parent"][:400]))
    body = "\n\n---\n\n".join(lines)
    answer = ("_（知识库命中，未走 LLM 决策）_\n\n" + body
              + "\n\n以上为知识库原文片段；需要我基于这些内容进一步解释可以直接追问。")
    total_ms = int((time.time() - t0) * 1000)
    STORE.add_message(sid, "assistant", answer,
                      {"plugin": "kb", "kb_direct": True,
                       "refs": [h["ref"] for h in hits[:3]],
                       "total_ms": total_ms, "llm_hops": 0})
    STORE.add_audit(sid, "kb", "kb_direct", {"question": text}, True,
                    "前置路由命中 %d 条" % len(hits), total_ms, user=user)
    STORE.log_usage(user, sid, "kb", "kb:direct", text, True,
                    "", total_ms, 0, 0)
    return {"ok": True, "answer": answer, "kb_direct": True,
            "refs": [h["ref"] for h in hits[:3]]}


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
        # 2026-11-26（P0-3c）：缓存 scope=权限范围摘要（T25）
        pat, how = CACHE.lookup(text, db_hint,
                                scope=qcache.authz_scope_hash((user or {}).get("role")),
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
    # 库级权限必须在缓存路径上再查一次：命中就执行，不经过 LLM 决策
    if not rbacmod.can_use_db((user or {}).get("role"), db):
        return None

    # 直接执行存下来的 SQL（仍然过 nl2s 的 guard + 库白名单，安全不放松）
    t1 = time.time()
    rows, cols, ex_err = None, None, None
    try:
        from plugins.nl2s import api as nlapi
        rows, cols, ex_err = nlapi.guard_and_execute(
            sql, db, 100, extra_dbs=nlapi.extra_dbs())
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
                       "llm_hops": 0, "db": db, "sql": sql,
                       "question": text})
    # SQL 透出（排错用）：缓存命中的回答看不到 SQL，出问题时无从核对口径。
    STORE.add_audit(sid, "cache", "cache_hit",
                    {"question": text, "db": db, "sql": sql[:1000]}, True,
                    "命中 pattern#%s (%s)" % (pat["id"], how), total_ms,
                    user=user)
    STORE.log_usage(user, sid, "cache", "cache:" + how, text, True, "",
                    total_ms, 0, 0)
    return {"ok": True, "answer": answer, "cache_hit": True,
            "matched_by": how, "rows": preview, "row_count": len(rows or []),
            "saved_ms": saved_ms, "db": db, "sql": sql, "sql_source": "cache"}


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


# 文件名里不能出现的字符：Windows 最严，按它对齐即可跨平台。
# 换行/制表也一并清掉——会话标题来自用户原话，可能带换行。
_FILENAME_BAD = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _safe_filename(text, limit=48):
    """把标题压成安全的文件名片段。

    为什么限长 48 而不是更长：Windows 全路径上限 260 字符，下载目录一深
    （C:\\Users\\xxx\\Downloads\\...）就容易超；同时太长的文件名在资源管理器里
    也只显示前几十个字，再长没有意义。
    """
    s = _FILENAME_BAD.sub("_", str(text or ""))
    s = " ".join(s.split())              # 折叠空白
    s = s.strip(" ._")                   # 首尾的点和下划线在 Windows 上会被吞
    if len(s) > limit:
        s = s[:limit].rstrip()
    return s


def _build_xlsx(rows, cols, sql="", db="", question="", truncated=False,
                row_limit=0, generated_at=""):
    """把查询结果写成 .xlsx 字节串；没有 openpyxl 时返回 None。

    两个 sheet：
      1. 数据      —— 原样结果表，首行冻结 + 自动列宽，可直接给业务用
      2. 查询信息  —— 原始问题、库、SQL、生成时间、是否被截断
    为什么单独放"查询信息"而不塞进数据表顶部：塞进去会破坏"第一行是表头"，
    openpyxl/pandas 再读回来就多出一堆空行；单独一张表既不干扰数据也不丢证据。

    截断写在这里，且用文字说清"库里可能还有更多"，不做静默截断
    ——与页面上的截断提示保持同一口径。
    """
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, PatternFill
        from openpyxl.utils import get_column_letter
    except Exception:  # noqa: BLE001
        return None

    wb = Workbook()
    ws = wb.active
    ws.title = "数据"

    head = Font(bold=True)
    fill = PatternFill("solid", fgColor="F2F4F7")
    for j, name in enumerate(cols, 1):
        c = ws.cell(row=1, column=j, value=str(name))
        c.font = head
        c.fill = fill

    def _cell(v):
        """DB 值 -> Excel 能写的类型。

        Decimal 转 float（Excel 没有定点小数；两位金额不会失真）；
        None 留空而不是写 "None"，否则导出后没法参与计算。
        """
        if v is None or isinstance(v, (bool, int, float, str)):
            return v
        try:
            from decimal import Decimal
            if isinstance(v, Decimal):
                return float(v)
        except Exception:  # noqa: BLE001
            pass
        return str(v)

    for i, r in enumerate(rows or [], 2):
        for j, name in enumerate(cols, 1):
            val = r.get(name) if isinstance(r, dict) else None
            ws.cell(row=i, column=j, value=_cell(val))

    ws.freeze_panes = "A2"
    for j, name in enumerate(cols, 1):
        width = len(str(name)) * 2
        for r in (rows or [])[:200]:
            v = r.get(name) if isinstance(r, dict) else None
            if v is not None:
                width = max(width, len(str(v)) * 2)
        ws.column_dimensions[get_column_letter(j)].width = min(max(width, 8), 48)

    info = wb.create_sheet("查询信息")
    truncated_note = ("是（库里符合条件的记录可能更多）"
                      if truncated else "否（已包含全部结果）")
    meta = [
        ("生成时间", generated_at),
        ("原始问题", question),
        ("数据库", db),
        ("导出行数", len(rows or [])),
        ("是否被截断", truncated_note),
        ("取数上限", row_limit if truncated else ""),
        ("说明", "重跑原始 SQL 取数；导出时库中数据可能与提问时不同"),
        ("SQL", sql),
    ]
    for i, (k, v) in enumerate(meta, 1):
        info.cell(row=i, column=1, value=k).font = head
        vc = info.cell(row=i, column=2, value=v)
        if k == "SQL":
            vc.alignment = Alignment(wrap_text=True, vertical="top")
    info.column_dimensions["A"].width = 14
    info.column_dimensions["B"].width = 80

    import io as _io
    buf = _io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


DEFAULT_DB = os.environ.get("PLATFORM_DEFAULT_DB") or "excel_import"

# 多轮上下文读多少条消息。窗口本身有字符预算兜底，这里只要够覆盖
# 会话长度即可——实测最长会话 172 条（86 轮）。
HISTORY_MSGS = 200

# 库可访问性探测缓存。catalog 子目录只说明"曾经导入过"，不代表现在连得上：
# 实测 data/catalog/ 下有 e2s_demo / e2s_dirty / e2s_probe_* 等测试残留，
# 库要么已删、要么没给 bi_ro 授权（1044），但它们照样被当成"可用库"
# 塞进决策 prompt，模型挑中就直接报权限错。
# 缓存 5 分钟：库权限变更不频繁，而每条请求探一遍所有库太贵。
_DB_REACH = {}
_DB_REACH_TTL = 300


def _db_reachable(db):
    """这个库现在真的能连吗（缓存）。失败按"不可用"处理。"""
    now = time.time()
    hit = _DB_REACH.get(db)
    if hit and now - hit[1] < _DB_REACH_TTL:
        return hit[0]
    ok = True
    try:
        from plugins.nl2s import db as nl2sdb
        _rows, _cols, err = nl2sdb.execute("SELECT 1 AS ok", db, max_rows=1)
        ok = not err
    except Exception:                      # noqa: BLE001  含 1044 无权限
        ok = False
    _DB_REACH[db] = (ok, now)
    return ok


def _session_anchor(sid, scan=5):
    """会话第一句实质问题，供滑动窗口当锚点。

    单独查有两个原因：
      1. 窗口只读最近 N 条，长会话里第一句根本不在其中（实测 86 轮的会话
         第一句在 id 477，而窗口只到最近 200 条之后）；
      2. 要跳过开头的寒暄（「你好」当主题会误导模型）。
    """
    try:
        for m in STORE.first_messages(sid, role="user", limit=scan):
            c = (m.get("content") or "").strip()
            if c and not ctxmod.is_pleasantry(c):
                return c[:120]
    except Exception:                      # noqa: BLE001  拿不到就当没有锚点
        return ""
    return ""


def _known_dbs():
    """nl2s/dml 真正可用的库：语义层配置 + catalog 子目录。

    LLM 会把「订单」臆造成 order_db；只补空 db 不够，未知库名必须回退，
    否则插件直接报「catalog 中没有表索引」。
    """
    known = set()
    try:
        from plugins.nl2s import metrics as metricmod
        known |= set(metricmod.list_dbs())
    except Exception:  # noqa: BLE001
        pass
    try:
        known |= {d for d in os.listdir(opaths.CATALOG_DIR)
                  if os.path.isdir(os.path.join(opaths.CATALOG_DIR, d))}
    except OSError:
        pass
    if not known:
        return known
    # 只留现在连得上的库。全都不通时按"数据库服务挂了"处理，
    # 不返回空集合——那会让用户看到"没有可用库"，比报权限错更难查。
    alive = {d for d in known if _db_reachable(d)}
    return alive or known


def _known_dbs_for(role):
    """按角色裁剪后的可用库。决策前就裁剪，LLM 看不到无权库；
    事后 can_use_db 仍保留作兜底（缓存/直连路径也要过）。"""
    return {d for d in _known_dbs() if rbacmod.can_use_db(role, d)}


def _dbs_for_decision(role, picked_db=None):
    """决策 prompt 里摊给模型看的库列表。

    用户在前端显式选了库 → **只给这一个**。

    为什么不"给全部然后靠回退纠正"：模型会从列表里挑，而一旦它挑中的库
    在 allowed_dbs 里，回退逻辑就不触发。实测「最近什么产品卖的最多」被挑到
    e2s_demo（catalog 里的测试残留、bi_ro 无权限），直接报 1044。
    用户已经选过的东西，不该再由模型二次决定。
    """
    if picked_db:
        return (picked_db,)
    return tuple(sorted(_known_dbs_for(role)))


def _db_from_text(text, known=None):
    """从句子里提取用户显式写的库名（「excel_import 库里…」）。

    2026-11-21 QA D5 实测：句子里带库名时指标快路径匹配不到（candidates 返回空），
    于是落到缓存/LLM，出现"同一问题两种口径"（16 行 vs 20 行）。这里把
    文本里的库名提升为 picked_db，让指标/缓存/分发都按同一库执行。
    只认 catalog/语义层里真实存在的库，避免把「订单库」这种泛称当库名。
    """
    known = known if known is not None else _known_dbs()
    for m in re.finditer(r"([A-Za-z][A-Za-z0-9_]{2,})\s*(?:库|数据库)", text or ""):
        cand = m.group(1)
        if cand in known:
            return cand
    for m in re.finditer(r"`([A-Za-z][A-Za-z0-9_]{2,})`", text or ""):
        cand = m.group(1)
        if cand in known:
            return cand
    return ""


def _catalog_dirs():
    """catalog 里有结构的库（导入 Excel 后 e2s 会在这里生成目录）。"""
    base = getattr(opaths, "CATALOG_DIR", "")
    try:
        return {d for d in os.listdir(base)
                if not d.startswith("_") and os.path.isdir(os.path.join(base, d))}
    except OSError:
        return set()


def _dbs_payload(role):
    """库选择器数据源：MySQL 实时库 ∪ catalog 目录，分两个维度标注。

    旧实现按"每库一个子目录"读 CATALOG_DIR，但 catalog 实际是每库一个
    .json 文件（见 metrics.list_dbs），接口永远返回空、前端下拉框只剩
    「自动识别」，用户只能靠改问法带库名（2026-11-19 用户反馈）。

    现在的语义（2026-11-21 加导入功能后再收一次）：
    - 数据源 = SHOW DATABASES ∪ catalog 目录。
      为什么并集：刚导入的库，查询账号可能还没被授权 SELECT，
      SHOW DATABASES 看不到它（MySQL 只列有权限的库）。只看 live 的话，
      用户导入完发现下拉框里没有这个库，等于白导。
    - configured：语义层（指标口径）是否配置 → 决定能不能"指标速查"；
    - queryable：查询账号能不能看见这个库 → 决定能不能真的查。
      两个维度分开，前端才不会把"没授权"说成"没配置"。
    - RBAC 过滤永远生效（缓存快路径同款检查，审计 C5）。
    """
    from plugins.nl2s import metrics as metricmod
    from plugins.nl2s import api as nlapi
    configured = set(metricmod.list_dbs())
    live = set(nlapi.list_databases())
    names = live | configured | _catalog_dirs()
    items = [{"name": d,
              "configured": d in configured,
              "queryable": d in live}
             for d in sorted(names) if rbacmod.can_use_db(role, d)]
    default_db = DEFAULT_DB if rbacmod.can_use_db(role, DEFAULT_DB) \
        else (items[0]["name"] if items else "")
    return {"ok": True, "dbs": [x["name"] for x in items],
            "items": items, "default": default_db,
            # 降级标记：live 为空说明查询账号连不上或没权限，
            # 前端据此提示"库列表可能不全"，而不是默默少几项。
            "degraded": not live}


def _with_default_db(text, db=None):
    """用户没提库名时补一句默认库。

    实测：问「客户都在哪些城市」，主 LLM 会反问「请提供数据库名」而不是直接查。
    平台只有一两个业务库，默认库应该是配置，不该让用户每次都说。
    db：前端库选择器选中的库（None=用全局 DEFAULT_DB）。

    只对**数据类问题**加注释（实测踩过：无脑加会把「报销流程是什么」这类
    文档问题带偏——决策 LLM 看到"默认库"就把制度问题当成查数直接回答了，
    知识库插件反而没人理）。文档/闲聊问题不加，让 kb 正常被路由。
    """
    db = (db or DEFAULT_DB or "").strip()
    t = text or ""
    if "库" in t or db in t:
        return t
    if not _looks_like_data_query(t):
        return t
    return "%s（默认库：%s）" % (t, db)


# 待澄清的候选：sid -> {q, options, ts}
# 进程内存储，重启丢失；丢了就当成新问题重来，不会给错答案。
CLARIFY = {}
CLARIFY_TTL = 600


def _answer_metric(sid, text, db, m, user, t0):
    """执行指标 SQL 并排版。失败返回 None，让上层回退到 LLM。"""
    try:
        from plugins.nl2s import api as nlapi
        from orchestrator import render as rendermod

        # 多取 1 行探测截断（2026-11-21 指标审查：静默只回 2 行是"看起来对的错答案"）
        probe_limit = 101
        sql, err = nlapi.guard(m["sql"], probe_limit, db=db,
                               extra_dbs=nlapi.extra_dbs())
        if err:
            return None
        rows, cols, ex = nlapi.execute(sql, db, probe_limit)
        if ex:
            return None
        truncated = len(rows) > 100
        if truncated:
            rows = rows[:100]

        data = {"rows": rows, "columns": cols, "sql": sql,
                "table_used": [m.get("base") or ""], "row_count": len(rows),
                "truncated": truncated, "row_limit": 100,
                "path": "metric", "metric": m["metric"], "metric_name": m["name"]}
        env = {"ok": True, "data": data,
               "meta": {"plugin": "nl2s", "version": "metric", "elapsed_ms": 0}}
        # build_answer 内部已经声明过截断（只说一次），这里不要再补一句，
        # 否则同一条回答里出现两个"前 N 行"（实测 50 vs 100 打架）。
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
                           "total_ms": elapsed, "question": text})
        STORE.add_audit(sid, "nl2s", "metric_answer",
                        {"question": text, "db": db, "metric": m["metric"],
                         "sql": sql[:1000]},
                        True, sql[:200], elapsed, user=user)
        STORE.log_usage(user, sid, "nl2s", "metric:" + m["metric"], text, True,
                        "", elapsed, 0, 0)
        return {"ok": True, "answer": answer, "plugin": "nl2s",
                "path": "metric", "metric": m["metric"], "db": db,
                "sql": sql, "sql_source": "metric",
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


def _strip_db_mentions(text):
    """去掉句子里的「<db> 库/数据库」片段，供指标匹配使用。

    指标匹配器把英文库名当"说不清的实体"会拒绝（这是对的：它不认识库名）。
    但用户写「excel_import 库里每个城市的订单数」时，库名只是上下文，
    不该让它挡住指标命中。这里只在**匹配前**清洗，用户原话仍原样入库。
    """
    return re.sub(r"[A-Za-z][A-Za-z0-9_]{2,}\s*(?:数据库|库)[里内中]?\s*",
                  "", text or "").strip()


def _try_metric(sid, text, user, t0, picked_db=None):
    """指标快路径：唯一答案直接出数；多个候选就摆给用户选。

    为什么不让代码替用户选：不同库里的同义词可能指向不同指标
    （「工单量」在售后库是工单，在订单库会因「单量」命中订单量）。
    猜错的代价是一个看起来对的错数字；让用户点一下的代价是一句话。

    picked_db：前端库选择器选中的库。**已显式选库时不再弹跨库歧义**
    （2026-11-21 QA 实测：选了 demo_aftersale 还让用户选 1/2）。
    """
    try:
        from plugins.nl2s import metrics as metricmod
        if "nl2s" not in rbacmod.allowed_plugins((user or {}).get("role")):
            return None
        cands = metricmod.candidates(text)
        if not cands:
            cleaned = _strip_db_mentions(text)
            if cleaned and cleaned != text:
                cands = metricmod.candidates(cleaned)
        # 指标快路径也是"旁路"：命中就直接执行，不经过插件分发，
        # 所以库级权限要在这里再查一次（审计 C5）。
        cands = [c for c in cands
                 if rbacmod.can_use_db((user or {}).get("role"), c.get("db"))]
        if picked_db:
            cands = [c for c in cands if c.get("db") == picked_db]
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
                            "候选 %d 个" % len(cands), elapsed, user=user)
            return {"ok": True, "answer": answer, "needs_clarify": True,
                    "path": "clarify", "llm_hops": 0,
                    "options": [{"db": c["db"], "metric": c["result"]["metric"],
                                 "name": c["result"]["name"]} for c in cands]}

        c = cands[0]
        return _answer_metric(sid, text, c["db"], c["result"], user, t0)
    except Exception:  # noqa: BLE001
        return None


def _degraded_mode():
    """是否走降级模式（一次 LLM 都不调）。

    取值：
      PLATFORM_DEGRADED=1/true/on/yes  强制降级（模型维护、限流、演示省成本）
      PLATFORM_DEGRADED=auto           熔断器处于 OPEN 时自动降级
      未设置 / 其它                     正常

    为什么默认不自动降级：熔断器的半开探测需要"真的发起一次调用"才能恢复，
    全部短路会让它一直停在 OPEN。auto 只在明确长时间停机时用；
    日常故障不需要它——熔断打开时 orch.handle 会在发 HTTP 之前就抛错，
    不会干等 60 秒超时。
    """
    raw = (os.environ.get("PLATFORM_DEGRADED") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw == "auto":
        try:
            return bool(ollm.breaker_status().get("open"))
        except Exception:  # noqa: BLE001
            return False
    return False


def handle_chat(sid, text, user=None, picked_db=None):
    """核心：一条用户消息 → 权限裁剪 → 调度 → 回复。

    picked_db：前端库选择器传来的库名（可为 None=自动识别）。
    只影响 nl2s/dml 的 db 参数与决策提示；kb/e2s 不受它影响。
    """
    t0 = time.time()
    user = user or {}
    role = user.get("role") or "cs"
    # 选择器传来的库名必须真实存在于 catalog（防注入任意文本进决策提示）。
    # 注意 catalog 是每库一个 .json 文件（见 metrics.list_dbs），不能用
    # isdir 遍历——以前这么写 valid 永远是空集，用户选的库在入口就被洗掉，
    # LLM 只能反问「请提供 db 参数」（2026-11-19 用户截图实证）。
    if picked_db:
        picked_db = picked_db.strip()
        from plugins.nl2s import metrics as _metricmod
        if picked_db not in set(_metricmod.list_dbs()) \
                or not rbacmod.can_use_db(role, picked_db):
            picked_db = None
    # 句子里显式写的真实库名也当成"选了库"（QA D5：带库名时指标/缓存口径不一致）
    if not picked_db:
        picked_db = _db_from_text(text, known=_known_dbs_for(role)) or None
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
                        "角色 %s 无写权限" % role, int((time.time() - t0) * 1000),
                        user=user)
        STORE.log_usage(user, sid, "-", "denied:write", text, False,
                        "PERMISSION_DENIED", int((time.time() - t0) * 1000))
        return {"ok": False, "answer": msg, "denied": True,
                "reason": "no_write_permission"}

    # 0.6 会话上下文：追问要结合上文改写，否则「那广州呢」脱离上下文无法理解。
    #     注意：改写只影响发给 LLM 的文本，不影响缓存匹配（缓存用原话）。
    history_msgs = STORE.list_messages(sid, limit=HISTORY_MSGS)
    # 把刚写入的「当前这句」从历史里去掉：它是 query 本身，不是上文。
    # 否则 orchestrator 一看到非空 history 就禁用规则路由（实测多轮时
    # 第二个数据问题会被 LLM 直接答成「缺少数据库信息」）。
    if history_msgs and history_msgs[-1].get("role") == "user" \
            and (history_msgs[-1].get("content") or "") == text:
        history_msgs = history_msgs[:-1]
    llm_text = ctxmod.rewrite_followup(text, history_msgs)
    is_followup = (llm_text != text)
    # 「X呢」不等于追问：能被语义层直接识别的问法是**完整问题**。
    # 实测（2026-11-24 用户截图）：问「总销售额呢」被判成追问 → 跳过指标
    # 快路径 → 走 LLM，且改写被迫拼上上一轮的「每个城市的订单数」→ 生成
    # 按城市分组的 SQL，答成了"各城市销售额"。
    # 判据用指标匹配器本身：它能命中，说明这句话自带指标，不缺上下文。
    if is_followup:
        try:
            from plugins.nl2s import metrics as _mtr
            if _mtr.candidates(text):
                is_followup = False
                llm_text = text          # 撤销改写，用原话走确定性路径
                STORE.add_audit(sid, "-", "followup_override", {"text": text},
                                True, "「X呢」命中语义层指标，按完整问题处理", 0,
                                user=user)
        except Exception:                # noqa: BLE001  指标模块异常不影响主链路
            pass
    # 轻量会话背景（2026-11-21）：非追问也带一点上文。追问走完整 history；
    # 独立问题只带一句"此前聊过什么"的事实说明，经 system 通道注入
    # 决策/总结 prompt（不进路由参数、不进缓存、不拼进问题文本）。
    # 解决：上一问「每个城市有多少订单」+ 本轮「按销售额排序」，
    # 以前模型只看到残缺指令，现在能参考背景补全。
    # 2026-11-24：统一走 build_window（滑动窗口 + 背景一次算好），
    # 且必须在 rewrite_followup 判定出 is_followup 之后再算。
    ctx_window = ctxmod.build_window(history_msgs, is_followup=is_followup,
                                     anchor=_session_anchor(sid))
    ctx_history = ctx_window["history"]
    ctx_hint = ctx_window["hint"]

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
        m = _try_metric(sid, text, user, t0, picked_db=picked_db)
        if m is not None:
            return m

    # 0.8 查询缓存：命中则跳过 LLM 全链路（约 7s -> 数百 ms）
    # 三种情况不进缓存：
    #   1. 追问   —— 依赖上文，单看这句话匹配不到正确的 pattern
    #   2. 要分析 —— 缓存只有原始数据，给不了分析
    #   3. 多轮会话中（有历史时，缓存返回的 JSON 格式和追问体验不一致）
    if not is_followup and not want_analysis:
        # 2026-11-21 平台审查 S-02：以前恒传 db_hint=None，用户在库选择器
        # 里显式选的库在缓存路径被忽略——同问题双库沉淀时静默返回另一个库的数据。
        # 现在显式选库时按库硬过滤；自动识别仍允许跨库（由 pattern 自己的 db 决定）。
        cached = _try_cache(sid, text, db_hint=(picked_db or None),
                            user=user, t0=t0)
        if cached is not None:
            return cached
        # 缓存未命中再试知识库直通；两者都没命中要**继续走主 LLM**，
        # 不能 return None（否则所有 LLM 查询/写意图都会 500）。
        r = _try_kb_direct(sid, text, user, t0)
        if r:
            return r

    # 1. 主 LLM 决策（只给它有权限的插件）
    degraded = _degraded_mode()
    try:
        # 不要加 except TypeError 兜底：那会把 orch 内部的真实 bug 吞掉，
        # 静默降级成无权限裁剪的调用（实测踩过，表现为权限失效但无报错）。
        # 第一次决策用干净文本：库名注释会把文档类问题带偏（实测踩过：
        # 「报销流程是什么（默认库：excel_import）」被决策 LLM 当成查数直接回答）。
        # db 的注入改走两道保险：①决策后参数强制覆盖（下方 1.2）；
        # ②没调插件且像数据问题时，兜底重试才带库提示（下方 fallback）。
        # 只有追问才把上文交给决策层；独立新问题交给规则路由，
        # 避免历史把工具调用带偏（规则看不到上文，但独立问题不需要）。
        # 2026-11-25 P0：循环模式下写操作会绕过本函数末尾的 GATE.needs_confirm
        # （它在 orch.handle 返回之后才判，而循环内部早已 execute）。
        # 这里把闸门下沉成 guard 回调：执行前判，拦下就交回平台建确认卡。
        def _write_guard(name, prm):
            # 先用 manifest 默认值归一：e2s 缺 mode 时默认 import（真要写），
            # 不归一会把它当"无 mode"误判；kb 缺 mode 时默认 search（安全）。
            # 与单跳路径 main._apply_param_defaults 同一套规则，不另立标准。
            try:
                rec = orch._find_record(opaths.PLUGINS_ROOT, name)
                p2 = orch._apply_param_defaults(rec, prm) if rec else (prm or {})
            except Exception:  # noqa: BLE001  拿不到默认值就按原参数判（更保守）
                p2 = prm or {}
            try:
                return not GATE.needs_confirm(name, p2)
            except Exception:  # noqa: BLE001  fail-closed：判不了就当需确认
                return False

        res = orch.handle(llm_text, timeout_s=120, dry_run=False,
                          allow_retry=True, only_plugins=allowed,
                          history=(ctx_history if is_followup else []),
                          context_hint=ctx_hint,
                          inproc=INPROC, default_db=(picked_db or DEFAULT_DB),
                          allowed_dbs=_dbs_for_decision(role, picked_db),
                          degraded=degraded, guard=_write_guard)
    except ollm.LLMError as e:
        # 审计 C7 降级面：云端模型挂掉/熔断时，给用户一句人话，
        # 并明确告知哪些能力仍然可用（指标速查、缓存命中、DML 模板都不走 LLM）。
        # 以前这里落进通用 except，用户看到的是「调度出错：LLM 服务熔断中…」。
        st = ollm.breaker_status()
        if st.get("open"):
            cause = "熔断保护中，约 %ds 后自动恢复" % st.get("wait_s", 0)
        elif e.status is None:
            cause = "网络异常（连不上模型服务）"
        else:
            cause = "模型服务返回 HTTP %s" % e.status
        msg = ("AI 服务暂时不可用（%s）。\n\n"
               "**仍然可用**：指标速查（如「本月销售额」）、历史缓存回答、"
               "知识库沉淀。\n服务恢复后重新提问即可；如果是本地网络问题，"
               "检查 `.env` 里的 `LLM_API_BASE`。" % cause)
        elapsed_llm = int((time.time() - t0) * 1000)
        STORE.add_message(sid, "assistant", msg, {"llm_unavailable": True})
        STORE.add_audit(sid, "-", "llm_unavailable", {"text": text}, False,
                        str(e)[:160], elapsed_llm, user=user,
                        error_code="LLM_UNAVAILABLE")
        STORE.log_usage(user, sid, "-", "llm_unavailable", text, False,
                        "LLM_UNAVAILABLE", elapsed_llm)
        return {"ok": False, "answer": msg, "llm_unavailable": True,
                "llm_breaker": st}
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        STORE.add_message(sid, "assistant", "调度出错：%s" % e, {"error": tb[-800:]})
        return {"ok": False, "error": str(e), "answer": "调度出错：%s" % e}

    decision = res.get("decision") or {}
    plugin = decision.get("plugin")
    params = decision.get("params") or {}

    # 2026-11-25 P0 纵深防御：循环结果如果连决策都没有，就不许当成"读操作"放过去。
    # 以前 decision=None 时 plugin=None，下面所有闸门（RBAC/库校验/写确认）全部跳过，
    # 而循环内部可能已经写完了——这是最危险的一条。现在直接拒绝。
    if res.get("loop") and not plugin and res.get("steps"):
        ran = [s.get("plugin") for s in (res.get("steps") or [])]
        msg = ("调度没有交出可校验的决策，出于安全考虑本次不执行任何操作。\n\n"
               "（涉及的步骤：%s）" % "、".join(str(x) for x in ran if x))
        STORE.add_message(sid, "assistant", msg, {"decision_missing": True})
        STORE.add_audit(sid, "-", "decision_missing", {"text": text}, False,
                        "loop 结果缺 decision，拒绝执行", elapsed,
                        user=user, error_code="DECISION_MISSING")
        return {"ok": False, "answer": msg, "error": "DECISION_MISSING"}

    # 1.2 库选择器：用户明确选了库时，nl2s/dml 的 db 参数以用户选择为准
    #     （LLM 只能从问题文本猜库；选择器是显式意图，优先级更高）
    if picked_db and plugin in ("nl2s", "dml") \
            and rbacmod.can_use_db(role, picked_db):
        params["db"] = picked_db
    # LLM 决策会把 db 留空，也会臆造「order_db」这类不存在的库。
    # 平台既然配了 DEFAULT_DB/已知库清单，就在这里校验并回退；
    # 显式选择器优先级最高。
    if plugin in ("nl2s", "dml"):
        db_now = str(params.get("db") or "").strip()
        known = _known_dbs_for(role)
        if not db_now or (known and db_now not in known):
            cand = picked_db or DEFAULT_DB
            if (not known or cand in known) and rbacmod.can_use_db(role, cand):
                params["db"] = cand

    # 1.5 决策波动兜底：明明是数据问题，LLM 却"直接回答"了（实测偶发）。
    #     这会让查询走不到插件，也就永远采集不进知识库。重试一次。
    #     但**必须有预算**：重跑一次 = 多一次 hop1 决策 + 可能的多一次总结，
    #     以前无条件重试，最坏情况下整个请求成本翻倍（审计 P1 #13）。
    if (not plugin) and "nl2s" in allowed \
            and (picked_db or _looks_like_data_query(text)):
        if _fallback_allowed():
            try:
                # 2026-11-25 P0：兜底重跑也是 orch.handle，若循环开着会再进一次循环，
                # 同样必须带 guard——否则这里成了第二个绕过口（写操作直接执行）。
                res2 = orch.handle(_with_default_db(text, picked_db), timeout_s=45,
                                   dry_run=False, allow_retry=False,
                                   only_plugins=allowed, inproc=INPROC,
                                   context_hint=ctx_hint,
                                   default_db=(picked_db or DEFAULT_DB),
                                   allowed_dbs=tuple(sorted(_known_dbs_for(role))),
                                   guard=_write_guard)
                d2 = res2.get("decision") or {}
                if d2.get("plugin"):
                    res = res2
                    decision = d2
                    plugin = d2.get("plugin")
                    params = d2.get("params") or {}
                    STORE.add_audit(sid, plugin, "fallback_retry", {"text": text}, True,
                                    "决策兜底重跑命中插件", 0, user=user)
            except Exception as e:  # noqa: BLE001  兜底失败就用原结果
                sys.stderr.write("[fallback] 重跑失败：%s\n" % e)
        else:
            sys.stderr.write("[fallback] 触发频率上限（%d/min），本次不重跑\n"
                             % FALLBACK_BUDGET)

    elapsed = int((time.time() - t0) * 1000)

    # 2. 越权兜底：就算 LLM 选了不该用的插件，也拦住
    if plugin and not rbacmod.can_use_plugin(role, plugin):
        msg = ("你没有权限使用 `%s` 插件（当前角色：%s）。\n\n可用的有：%s"
               % (plugin, rbacmod.ROLE_LABEL.get(role, role),
                  "、".join(allowed)))
        STORE.add_message(sid, "assistant", msg, {"denied": True, "plugin": plugin})
        STORE.log_usage(user, sid, plugin, "denied", text, False, "PERMISSION_DENIED", elapsed)
        return {"ok": False, "answer": msg, "denied": True}

    # 2.5 库级兜底：插件有权限 ≠ 这个库有权限
    if plugin == "nl2s" and not rbacmod.can_use_db(role, params.get("db")):
        msg = ("你的角色（%s）没有查询库 `%s` 的权限。"
               % (rbacmod.ROLE_LABEL.get(role, role), params.get("db")))
        STORE.add_message(sid, "assistant", msg, {"denied": True, "db": params.get("db")})
        STORE.log_usage(user, sid, plugin, "denied:db", text, False, "DB_FORBIDDEN", elapsed)
        return {"ok": False, "answer": msg, "denied": True}

    # 3. 写操作 → 模板级权限 + 人工确认
    #    needs_confirm 带参数：e2s 的 inspect 免确认，import 必须确认（审计 P0 #1）
    if plugin and GATE.needs_confirm(plugin, params):
        task = (params.get("params") or {}).get("task") or params.get("task") or ""
        # e2s 没有"模板"概念，权限已经在插件级（只有 boss 有）判定过；
        # 这里不要再拿空 task 去套 ROLE_TASKS，否则会给出一句
        # "不能执行写操作 ``" 的费解提示。
        if plugin == "dml" and not rbacmod.can_run_task(role, task):
            msg = ("你的角色不能执行写操作 `%s`。\n\n可执行的写操作：%s"
                   % (task, "、".join(rbacmod.ROLE_TASKS.get(role) or []) or "无"))
            STORE.add_message(sid, "assistant", msg,
                              {"denied": True, "task": task})
            STORE.log_usage(user, sid, plugin, "denied:" + str(task), text, False,
                            "TASK_FORBIDDEN", elapsed)
            return {"ok": False, "answer": msg, "denied": True}
        # 3.1 模板必须真实存在，否则**不许生成确认卡片**。
        # 实测事故（2026-11-23）：用户说「将充电器库存改为100件」，模型编了个
        # 不存在的 stock_adjust，平台照样弹出「确认执行」按钮；用户点了确认，
        # 才被告知"未知模板"。这个顺序是反的——确认按钮是问"要不要执行"，
        # 不是用来发现"根本执行不了"。让用户点一次再报错，等于骗一次点击。
        bad = _template_error(plugin, params)
        if bad:
            code, msg, hint = bad
            STORE.add_message(sid, "assistant", msg,
                              {"invalid_params": True, "plugin": plugin,
                               "params": params})
            STORE.log_usage(user, sid, plugin,
                            _intent_of(plugin, params, text), text, False,
                            code, elapsed)
            return {"ok": False, "answer": msg, "error": code}
        preview = _preview_write(plugin, params)
        p = GATE.put(sid, plugin, text, params, preview,
                     operator=(user or {}).get("id"))
        msg = ("这个操作会**修改数据库**，需要你确认后才会执行。\n\n"
               "- 操作：`%s`\n- 参数：`%s`\n" % (plugin, json.dumps(params, ensure_ascii=False)))
        if plugin == "e2s":
            msg = ("这个操作会**建表并覆盖同名表（DROP + CREATE）**，"
                   "需要你确认后才会执行。\n\n"
                   "- 库：`%s`\n- 路径：`%s`\n"
                   "- 模式：`%s`\n"
                   % (params.get("db"), params.get("path"),
                      params.get("mode") or "import"))
            tabs = (preview or {}).get("tables") or []
            if tabs:
                msg += "- 将导入：%s\n" % "、".join(
                    "`%s`(%s 行)" % (t.get("name"), t.get("rows")) for t in tabs[:8])
            bad = (preview or {}).get("skipped_rejected") or []
            if bad:
                msg += "- ⚠ 被拒绝的文件：%s\n" % "、".join(
                    "%s(%s)" % (b.get("file"), b.get("reason")) for b in bad[:5])
        if preview and preview.get("would_affect") is not None:
            msg += "- 影响行数：**%s**\n" % preview.get("would_affect")
        if preview and preview.get("preview_error"):
            msg += "- ⚠ 预演未完成：%s\n" % preview["preview_error"]
        msg += "\n确认无误请点「确认执行」，或点「取消」。"
        STORE.add_message(sid, "assistant", msg,
                          {"pending_id": p["id"], "plugin": plugin,
                           "params": params, "preview": preview,
                           "expires_in": gatemod.PENDING_TTL,
                           "needs_confirm": True})
        STORE.add_audit(sid, plugin, "require_confirm", params, True,
                        "待人工确认", elapsed, user=user)
        STORE.log_usage(user, sid, plugin, _intent_of(plugin, params, text),
                        text, True, "", elapsed, res.get("llm_hops") or 0)
        return {"ok": True, "needs_confirm": True, "pending": p, "answer": msg}

    # 4. 只读操作 → 直接返回
    answer = res.get("answer") or ""
    # SQL 透出（排错用）：envelope 是精简版，sql 字段被压成 "<str>"；
    # 必须从 raw_envelope 取真 SQL（与下方采集同一来源，见那份注释）。
    raw = res.get("raw_envelope") or res.get("envelope") or {}
    sql_out = (raw.get("data") or {}).get("sql") or ""
    if not isinstance(sql_out, str) or sql_out.startswith("<"):
        sql_out = ""  # 占位符/异常值不透出，避免前端展示 "<str>" 误导排错
    sql_out = sql_out[:1000]
    # 导出 Excel 需要的字段（question/db/row_count/truncated）必须一起落库：
    # 前端只传 message id，服务端靠这些字段重跑原 SQL。
    # 之前 meta 里只有 sql，导出时既不知道库名也不知道该声明多少行。
    _d = raw.get("data") or {}
    STORE.add_message(sid, "assistant", answer,
                      {"plugin": plugin, "decision": decision,
                       "envelope": res.get("envelope"),
                       "trace": res.get("trace").rows if res.get("trace") else [],
                       "llm_hops": res.get("llm_hops"),
                       "direct_render": res.get("direct_render"),
                       "analysed": res.get("analysed"),
                       "total_ms": elapsed,
                       "sql": sql_out,
                       "question": text,
                       "db": (params or {}).get("db") or DEFAULT_DB,
                       "row_count": len(_d.get("rows") or []),
                       "truncated": bool(_d.get("truncated")),
                       "row_limit": _d.get("row_limit"),
                       "sql_source": _d.get("path") or "llm"})
    err_code = ""
    env = res.get("envelope") or {}
    if not env.get("ok", True):
        err_code = (env.get("error") or {}).get("code") or ""
    audit_params = dict(params or {})
    if sql_out:
        audit_params["sql"] = sql_out
    STORE.add_audit(sid, plugin or "-", "read", audit_params, True,
                    answer[:200], elapsed, user=user,
                    error_code=err_code)
    STORE.log_usage(user, sid, plugin, _intent_of(plugin, params, text), text,
                    bool(env.get("ok", True)), err_code, elapsed,
                    res.get("llm_hops") or 0,
                    (env.get("meta") or {}).get("prompt_chars") or 0)

    # 自动采集：成功的 nl2s 查询入知识库（verified=0，等人工确认或高频自动转正）
    _harvest_if_good(plugin, params, text, raw, user, sid=sid)

    out = {"ok": True, "answer": answer, "plugin": plugin,
           "decision": decision, "envelope": env,
           "llm_hops": res.get("llm_hops") or 0}
    if res.get("degraded"):
        # 前端要能显示"当前降级"，否则用户会以为这就是模型的正常水平
        out["degraded"] = True
    if sql_out:
        out["sql"] = sql_out
        out["sql_source"] = (raw.get("data") or {}).get("path") or "llm"
    return out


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

    # 缓存准入：SQL 能跑 ≠ 口径对。销量题没有明细事实表、相对时间题没有
    # 时间过滤，都不允许沉淀——否则下次命中会直接返回错数（实测踩过）。
    ok_cache, why_cache = qcache.cache_eligible(question, checked)
    if not ok_cache:
        return done("skip", "semantic_suspect", why_cache)

    # 频次准入（2026-11-23 拍板）：成功复用 ≥N 次才入缓存（默认 3）。
    # 一次性的问题走慢路径就好——全都进缓存只会让快捷径越来越难管理，
    # 还会放大纠错 stale 残留。计数与「沉淀候选」共用 usage_log.q_norm
    # 同一份统计（log_usage 在本次回答前已记账，含当前这次）；
    # 手动「一键沉淀」走 verified=True 的独立入口，天然绕过本阈值。
    try:
        threshold = int(os.environ.get("PLATFORM_CACHE_ASK_THRESHOLD") or 3)
    except (TypeError, ValueError):
        threshold = 3
    if threshold > 1:
        norm = qcache.normalize_syn(question or "")
        asked = STORE.question_ask_count(norm)
        if asked < threshold:
            return done("skip", "below_threshold",
                        "成功提问 %d 次 < 阈值 %d，暂不入缓存" % (asked, threshold))

    try:
        pid = CACHE.harvest(question, db, checked, plugin="nl2s", verified=False,
                            creator=(user or {}).get("id") or "",
                            data_version=qcache.data_version(opaths.CATALOG_DIR, db),
                            scope=qcache.authz_scope_hash((user or {}).get("role")) or "")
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


def _kb_candidates(days=30, scope=None):
    """知识库候选：高频但还没沉淀进知识库的问题。

    这是"高频沉淀"真正落地的地方——不是让老板手动点按钮，
    而是系统自己算出"这个话题重复了 N 次，值得沉淀"。

    2026-11-23 与缓存准入合并为同一份计数（usage_log.q_norm）：
    候选在 2 次时露出（可手动一键沉淀提前入库），3 次时自动入缓存
    （PLATFORM_CACHE_ASK_THRESHOLD）。此前按原文分组，换个问法
    频次就断——同一话题问 4 次会显示成两条 n=2 的候选，阈值判定
    全部失灵，这是冗余背后的真 bug。
    """
    out = []
    try:
        top = STORE.question_top_norm(days, limit=40)
        for q in top:
            question = q.get("sample_question") or ""
            norm = q.get("q_norm") or ""
            if not norm or not question:
                continue
            # 只在查询类问题上做沉淀建议；写操作不走缓存
            if _looks_like_write(question):
                continue
            # 已经能被现有模式（精确或模糊）命中的，不算候选。
            # 组键就是 syn 归一问句，lookup 的 syn 层会命中整组——
            # 组里任何一种问法已有缓存，整组都不再算候选。
            # scope 要带：否则会把别的角色已沉淀的问题也当"未沉淀"
            pat, _how = CACHE.lookup(question, None,
                                     scope=qcache.authz_scope_hash(scope))
            if pat:
                continue
            if (q.get("n") or 0) < 2:
                continue          # 只出现一次的不值得沉淀
            out.append({
                "question": question,
                "norm": norm,
                "count": q.get("n"),
                "ok": q.get("ok"),
                "avg_ms": int(q.get("avg_ms") or 0),
                "suggest": "高频 %d 次，沉淀后可跳过 LLM（约省 7s/次）" % (q.get("n") or 0),
            })
    except Exception:  # noqa: BLE001
        pass
    return out[:20]


def _find_sql_for_question(question, db=None):
    """从沉淀/采集流水里找回这个问题最近一次成功生成的 SQL。

    以前是翻 audit 表找 `params.question`，但 audit 里**根本没存 SQL**，
    函数在命中时直接 `return None` —— 整个「一键沉淀」功能是死的
    （审计 P1 #8）。现在改成从 query_pattern / harvest_log 关联取真 SQL。
    """
    try:
        norm = qcache.normalize(question)
        if not norm:
            return None
        sql, _db = STORE.find_sql_for_question(norm, db)
        return sql or None
    except Exception:  # noqa: BLE001
        return None


def _owns_pending(p, user):
    """待确认项是不是这个人的。

    审计 C5：以前 do_confirm 只校验"角色能不能执行这个 task"，
    但 `p["session_id"]` 来自队列，谁拿到 pid 谁就能确认别人的写操作。
    有 pid 就等于有权限的模型是不能接受的——pid 只是随机串，不是授权。
    """
    role = (user or {}).get("role")
    if role == "boss":
        return True
    owner = STORE.session_owner(p.get("session_id"))
    if owner is None:
        return False
    return owner == (user or {}).get("id")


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
    if user is not None and p.get("plugin") == "dml" \
            and not rbacmod.can_run_task((user or {}).get("role"), task):
        return {"ok": False, "denied": True,
                "error": "你的角色（%s）不能执行写操作 `%s`"
                         % (rbacmod.ROLE_LABEL.get((user or {}).get("role"), "?"), task)}
    if user is not None and not _owns_pending(p, user):
        return {"ok": False, "denied": True,
                "error": "这条待确认操作不属于你，无法代为确认"}
    # 原子抢占：PENDING -> EXECUTING。
    # 必须先抢再执行：两个人同时点「确认」时，只有 rowcount==1 的那个往下走，
    # 另一个拿到 ALREADY_EXECUTING，不会把同一条写操作执行两遍（幂等）。
    # 校验放在抢占之前，是为了"无权限"不消耗掉这条确认（换个人仍可处理）。
    p, why = GATE.claim(pid, by=(user or {}).get("id"))
    if not p:
        return {"ok": False, "error": why or "待确认请求不存在或已过期"}
    operator = (user or {}).get("id") or p.get("operator") or ""
    t0 = time.time()
    try:
        rec = orch._find_record(opaths.PLUGINS_ROOT, p["plugin"])
        if rec is None:
            GATE.finish(pid, False, "插件不可用")
            return {"ok": False, "error": "插件不可用"}
        params = dict(p["params"])
        params["dry_run"] = False          # 人工确认后才是真写
        env, info = odispatch.run(rec, params, timeout_s=180,
                                  plugins_root=opaths.PLUGINS_ROOT)
        ok = bool(env.get("ok"))
        # 写操作的终态**只看业务结果**，不看下面这段"排版/记账"是否顺利。
        # 审计（2026-11-23）：写库已经在上面执行完了，之后构造回答时
        # sum(int(t.get("rows"))) 遇到 "1,2xx"、add_message 遇到 sqlite busy
        # 都会抛异常，被最外层的 except 接住 → GATE.finish(pid, False) →
        # 卡片显示"失败"，但数据库其实已经写成功。用户重发起 = 重复写。
        # 所以：先把终态定下来，再把排版和记账放进各自独立的 try。
        terminal_ok = ok
        terminal_detail = ""
        try:
            answer, terminal_detail = _confirm_answer(p, env, ok)
        except Exception as e:  # noqa: BLE001  排版失败不能改变业务终态
            sys.stderr.write("[confirm] 构造确认回答失败（业务已成功=%s）：%s: %s\n"
                             % (ok, type(e).__name__, e))
            answer = _confirm_fallback_answer(p, env, ok)
            terminal_detail = "answer_build_failed: %s" % type(e).__name__
        GATE.finish(pid, terminal_ok, terminal_detail)
        _confirm_record(p, env, ok, operator, t0, user, answer)
        return {"ok": ok, "answer": answer, "envelope": env}
    except Exception as e:  # noqa: BLE001
        STORE.add_audit(p["session_id"], p["plugin"], "write_confirmed",
                        p["params"], False, str(e)[:500],
                        int((time.time() - t0) * 1000), operator=operator,
                        user=user, error_code="INTERNAL")
        GATE.finish(pid, False, "%s: %s" % (type(e).__name__, str(e)[:300]))
        return {"ok": False, "error": str(e)}


def _safe_int(v, default=0):
    """把可能带千分位/空串/None 的值转成 int，绝不抛异常。

    实测事故：e2s 返回的 rows 有可能是 "1,2xx" 这种带逗号的字符串，
    裸 int() 抛 ValueError，被外层 except 接住后就把**已经写成功**的
    确认卡片标成了失败。
    """
    if v is None or isinstance(v, bool):
        return int(v or 0)
    if isinstance(v, int):
        return v
    try:
        return int(str(v).replace(",", "").replace("，", "").strip())
    except (TypeError, ValueError):
        return default


def _confirm_fallback_answer(p, env, ok):
    """排版彻底失败时的兜底话术：保证用户至少知道"到底写没写"。

    这条路径的存在本身就是重点——**业务已成功但文案挂了**时，
    不能返回一句"失败"，那是要用户去做重复操作。
    """
    if not ok:
        err = env.get("error") or {}
        return ("执行失败：`%s`（这是业务结果，不是文案问题；详情见审计）"
                % err.get("code"))
    d = env.get("data") or {}
    # 注意用词：这里**不能**出现"失败"两个字。业务已经写成功了，
    # 用户扫一眼看到"失败"就会去重做一次，那才是真正的危险。
    return ("已执行 `%s`，影响 **%s** 行。（详细文案未能生成，结果以审计记录为准）"
            % (p.get("plugin") or "", d.get("affected")))


def _confirm_answer(p, env, ok):
    """把执行结果排版成给人看的话。返回 (answer, 终态备注)。

    单独抽出来是为了能整体包在 try 里：排版出错**不许**改写业务终态。
    """
    if not ok:
        err = env.get("error") or {}
        return ("执行失败：`%s`\n\n%s\n\n提示：%s"
                % (err.get("code"), err.get("message"), err.get("hint", ""))), \
               (err.get("code") or "failed")
    d = env.get("data") or {}
    if p["plugin"] == "e2s":
        tabs = d.get("tables") or []
        failed = d.get("failed_files") or []
        answer = ("已导入 **%d** 张表、共 **%d** 行到 `%s`。"
                  % (len(tabs), sum(_safe_int(t.get("rows")) for t in tabs),
                     d.get("db") or ""))
        if failed:
            answer += ("\n\n⚠ **有 %d 个文件/表没有导入成功**，"
                       "不是全部完成：\n%s"
                       % (len(failed), "\n".join(
                           "- %s：%s" % (f.get("file") or f.get("table"),
                                         f.get("error"))
                           for f in failed[:8])))
        return answer, "imported=%d" % len(tabs)
    if p["plugin"] == "kb":
        answer = ("已导入 **%d** 个文档、**%d** 个分块到知识库。"
                  % (_safe_int(d.get("docs")), _safe_int(d.get("chunks"))))
        if d.get("skipped"):
            answer += "\n\n跳过 **%d** 个重复文档（内容哈希相同）。" % _safe_int(
                d.get("skipped"))
        detail = d.get("detail") or []
        if detail:
            answer += "\n\n" + "\n".join(
                "- %s（%d 块）" % (x.get("doc") or "未命名", _safe_int(x.get("chunks")))
                for x in detail[:8])
        return answer, "docs=%d" % _safe_int(d.get("docs"))
    answer = ("已执行 `%s`，影响 **%s** 行。%s\n\n```json\n%s\n```"
              % (p["plugin"], d.get("affected"),
                 "（值与原值相同，未实际改动）" if d.get("unchanged") else "",
                 json.dumps({k: d.get(k) for k in
                             ("task", "affected", "table", "unchanged")},
                            ensure_ascii=False, indent=2)))
    return answer, ("affected=%s" % d.get("affected"))


def _confirm_record(p, env, ok, operator, t0, user, answer):
    """写操作的记账：消息、审计、用量。整段独立 try。

    为什么要独立：这三步任何一步失败（sqlite busy / 磁盘满），都**不该**
    让用户看到"失败"——数据库早就写完了。失败只记 stderr，终态不变。
    """
    ms = int((time.time() - t0) * 1000)
    err_code = "" if ok else ((env.get("error") or {}).get("code") or "")
    try:
        STORE.add_message(p["session_id"], "assistant", answer,
                          {"confirmed": True, "plugin": p["plugin"],
                           "operator": operator, "envelope": env})
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[confirm] 写会话消息失败（业务 ok=%s）：%s: %s\n"
                         % (ok, type(e).__name__, e))
    try:
        STORE.add_audit(p["session_id"], p["plugin"], "write_confirmed",
                        p["params"], ok,
                        json.dumps(env.get("data") or env.get("error"),
                                   ensure_ascii=False)[:500],
                        ms, operator=operator, user=user,
                        error_code=err_code)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[confirm] 写审计失败（业务 ok=%s）：%s: %s\n"
                         % (ok, type(e).__name__, e))
    try:
        STORE.log_usage(user or {"id": operator or "u_confirm", "role": "ops",
                                 "dept": "写操作"},
                        p["session_id"], p["plugin"],
                        "write:" + str((p["params"].get("params") or {}).get("task") or ""),
                        p.get("question") or "", ok, err_code, ms)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[confirm] 写用量失败（业务 ok=%s）：%s: %s\n"
                         % (ok, type(e).__name__, e))


def do_cancel(pid, user=None):
    p = GATE.get(pid)
    if not p:
        return {"ok": False, "error": "待确认请求不存在或已过期"}
    task = (((p.get("params") or {}).get("params") or {}).get("task")
            or (p.get("params") or {}).get("task") or "")
    if user is not None and p.get("plugin") == "dml" \
            and not rbacmod.can_run_task((user or {}).get("role"), task):
        return {"ok": False, "denied": True,
                "error": "你的角色无权处理写操作 `%s`" % task}
    if user is not None and not _owns_pending(p, user):
        return {"ok": False, "denied": True,
                "error": "这条待确认操作不属于你，无法代为取消"}
    # 取消同样走原子状态迁移：正在执行（EXECUTING）的不能被取消掉，
    # 否则会出现"前端显示已取消、数据库其实写成功了"的假象。
    p, why = GATE.cancel(pid, by=(user or {}).get("id"))
    if not p:
        return {"ok": False, "error": why or "待确认请求不存在或已过期"}
    STORE.add_message(p["session_id"], "assistant", "已取消这次写操作，数据库未改动。",
                      {"cancelled": True})
    STORE.add_audit(p["session_id"], p["plugin"], "write_cancelled",
                    p["params"], True, "用户取消", 0, user=user)
    return {"ok": True}


# 演示快捷登录：角色→账号映射（与 store._seed_users 一致）。
ROLE_USERS = {"boss": "u_boss", "analyst": "u_analyst",
              "cs": "u_cs", "ops": "u_ops"}


def demo_login_enabled():
    """本机演示快捷登录开关（默认开，只对 loopback 生效）。

    这是只绑 127.0.0.1 的单机演示平台；每次登录都要去 .env 翻口令、
    记账号，体验很差。默认允许「点角色直接进」；部署到域名/反代时
    设 PLATFORM_DEMO_LOGIN=0 关闭。
    """
    return (os.environ.get("PLATFORM_DEMO_LOGIN") or "1").strip().lower() not in (
        "0", "false", "no", "off")


def _load_card_evidence(raw):
    """解析知识卡 evidence：兼容正常 JSON、双重编码、空值/坏值。

    learning_start 存的是 json.dumps(evidence)；如果调用方又 dumps 了一次
    （测试/旧代码），json.loads 一次会得到 str，再 events["correction"]=… 就 TypeError。
    """
    v = raw
    for _ in range(3):
        if isinstance(v, dict):
            return v
        if not isinstance(v, str):
            return {}
        try:
            v = json.loads(v or "{}")
        except (ValueError, TypeError):
            return {}
    return v if isinstance(v, dict) else {}


def _learning_preview_md(rows, limit=5):
    """把自我纠正后的结果行渲染成 **Markdown 表格**（写进 assistant 正文）。

    两个坑（2026-11-21 实测）：
    1. 以前这段用 `esc(...)` 拼 HTML，但 server.py 并没有 esc → 纠错成功后直接
       NameError，整条「纠正→自我改写→待审批」链路 500（用户只看到服务内部错误）；
    2. 前端 md() 会先对整段正文做转义，正文里的 `<b>/<table>` 只会显示成字面
       标签。所以正文只能给 Markdown，不能给 HTML。
    """
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    if not rows:
        return ""
    cols = list(rows[0].keys())[:6]
    out = ["", "| " + " | ".join(str(c) for c in cols) + " |",
           "|" + "|".join("---" for _ in cols) + "|"]
    for r in rows[:max(1, int(limit))]:
        out.append("| " + " | ".join(
            str(r.get(c, "")).replace("|", "\\|")[:60] for c in cols) + " |")
    return "\n".join(out)


def _is_loopback(addr):
    a = (addr or "").strip()
    return a in ("127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1")


def demo_host_ok(headers, client_addr):
    """演示快捷登录的加固前置条件（平台审查 S-03）。

    以前只看「连接来源是不是本机」就发 boss 会话 Cookie：
      - DNS rebinding 下浏览器访问 attacker.example 也解析到 127.0.0.1；
      - README 建议的同机 nginx 反代部署时，所有远程请求的来源都是 127.0.0.1；
      - 任意站点可以用 <img src="/quick?role=boss"> 做登录 CSRF。
    现在四道检查：演示开关、来源回环、Host 必须是本机白名单、
    来自反代（X-Forwarded-For）或跨站（Sec-Fetch-Site）一律拒绝。
    返回 (ok, 原因)。
    """
    if not demo_login_enabled():
        return False, "演示快捷登录已关闭（PLATFORM_DEMO_LOGIN=0）"
    if not _is_loopback(client_addr):
        return False, "演示快捷登录仅限本机访问"
    if headers.get("X-Forwarded-For") or headers.get("X-Real-IP"):
        return False, "检测到反向代理，演示快捷登录已禁用"
    host = (headers.get("Host") or "").strip().lower()
    hostname = host.split(":")[0].strip("[]")
    if hostname not in ("127.0.0.1", "localhost", "::1"):
        return False, "Host 不在本机白名单，拒绝演示登录"
    sfs = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sfs in ("cross-site", "same-site"):
        return False, "跨站请求，拒绝演示登录"
    return True, ""


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentPlatform/1.0"
    protocol_version = "HTTP/1.1"      # 支持 keep-alive，少一次握手

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def setup(self):
        """给每个连接设读超时。

        审计 P2：慢连接（只发一半 header/body）能长期占住一个线程。
        超时后 socket 抛异常，直接断开，不进入业务逻辑。
        """
        BaseHTTPRequestHandler.setup(self)
        try:
            self.connection.settimeout(REQUEST_TIMEOUT_S)
        except OSError:
            pass

    def _demo_login(self, body):
        """POST /api/login/demo {role}：本机演示快捷登录（无口令）。"""
        ok, why = demo_host_ok(self.headers, self.client_address[0])
        if not ok:
            return self._send_json(
                {"ok": False, "demo_disabled": not demo_login_enabled(),
                 "error": why}, 403)
        role = (body.get("role") or "").strip().lower()
        uid = (body.get("user_id") or "").strip() or ROLE_USERS.get(role) or ""
        u2 = STORE.get_user(uid) if uid else None
        if not u2:
            return self._send_json({"ok": False, "error": "未知角色或账号"}, 400)
        token = STORE.create_web_session(u2["id"])
        STORE.add_audit(None, "-", "login_demo",
                        {"user_id": u2["id"], "role": u2.get("role")}, True,
                        "本机演示快捷登录", 0, user=u2)
        return self._send_json(
            {"ok": True, "user": u2, "perm": rbacmod.view(u2.get("role")),
             "demo": True},
            headers=[("Set-Cookie", authmod.cookie_header(token))])

    def _change_password(self, body, user):
        """POST /api/password {new_password, confirm?}：登录后自助设口令。

        登录态下不再强制要旧口令（演示平台会话本身是 HttpOnly）；
        显式传了 old_password 就校验，避免被劫持的会话直接改密。
        """
        new = body.get("new_password") or body.get("password") or ""
        confirm = body.get("confirm")
        if confirm is not None and confirm != new:
            return self._send_json({"ok": False, "error": "两次输入的口令不一致"}, 400)
        ok, why = authmod.check_new_password(new)
        if not ok:
            return self._send_json({"ok": False, "error": why}, 400)
        old = body.get("old_password") or ""
        if old:
            if not STORE.verify_login(user["id"], old):
                return self._send_json({"ok": False, "error": "原口令不正确"}, 403)
        try:
            changed = STORE.set_password(user["id"], new)
        except ValueError as e:
            return self._send_json({"ok": False, "error": str(e)}, 400)
        if not changed:
            return self._send_json({"ok": False, "error": "账号不存在"}, 404)
        # 改密是"怀疑泄露"的标准动作：撤销该账号全部会话，旧 token 立即失效
        # （2026-11-21 平台审查 S-08）。
        revoked = STORE.delete_user_web_sessions(user["id"])
        STORE.add_audit(None, "-", "password_changed",
                        {"user_id": user["id"], "revoked_sessions": revoked},
                        True, "用户自助修改口令", 0, user=user)
        return self._send_json({"ok": True,
                                "revoked_sessions": revoked,
                                "message": "口令已更新，所有旧会话已失效，请重新登录"})

    def _run_e2s(self, params, timeout):
        """跑一次 e2s，返回 (env, info, 错误说明)。"""
        rec = orch._find_record(opaths.PLUGINS_ROOT, "e2s")
        if rec is None or not getattr(rec, "ok", False):
            return None, None, "插件 e2s 不可用（检查 plugins/e2s）"
        env, info = odispatch.run(rec, params, timeout_s=timeout,
                                  plugins_root=opaths.PLUGINS_ROOT)
        return env, info, ""

    def _read_upload_bytes(self):
        raw = self.headers.get("Content-Length") or "0"
        try:
            n = int(raw)
        except (TypeError, ValueError):
            raise ValueError("非法的 Content-Length")
        if n <= 0:
            raise ValueError("文件为空")
        if n > MAX_UPLOAD_BYTES:
            raise OverflowError(n)
        data = self.rfile.read(n)
        if data is None or len(data) != n:
            raise ValueError("文件传输不完整，请重试")
        return data

    def _batch_files(self, dirpath):
        """批次目录里的表格文件（与 e2s 收的扩展名保持一致）。"""
        try:
            return sorted(n for n in os.listdir(dirpath)
                          if os.path.splitext(n)[1].lower() in IMPORT_EXTS)
        except OSError:
            return []

    def _batch_target(self, body):
        """解析「要预检/导入的目标」：批次目录优先，兼容老的单个 path。

        批量导入不是前端循环调 N 次导入——那是 N 次建库动作，语义完全不同。
        正确做法是把同批文件放进一个目录，把目录交给 e2s：
        它原生支持目录递归，表名参数会当批次前缀（xxx_1、xxx_2）。
        """
        batch = (body.get("batch") or "").strip()
        if batch:
            d = batch_dir(batch)
            files = self._batch_files(d)
            if not files:
                raise ValueError("这个批次里没有可导入的表格文件")
            return d, batch, files
        rel = (body.get("path") or "").strip()
        if rel:
            real = resolve_upload_path(rel)
            return real, "", [os.path.basename(real)]
        raise ValueError("缺少批次号（batch）")

    def _import_upload(self, u, user):
        """POST /api/import/upload?name=xx.xlsx&batch=<批次号|省略>

        只落盘：不预检、不写库。
        为什么把预检拆出去：批量传 N 个文件时，每传一个就预检一次，
        等于把整批文件重复解析 N 遍（e2s 每次都读全目录）。
        传完再统一调 /api/import/preview 一次就够。

        batch 省略时新建批次：一次导入动作对应一个目录，
        最后整目录交给 e2s，走它的目录批量。
        """
        qs = parse_qs(u.query)
        raw_name = (qs.get("name") or [""])[0]
        batch = (qs.get("batch") or [""])[0].strip()
        try:
            safe = safe_upload_name(raw_name)
        except ValueError as e:
            return self._send_json({"ok": False, "error": str(e)}, 400)
        try:
            data = self._read_upload_bytes()
        except OverflowError:
            return self._send_json(
                {"ok": False,
                 "error": "单个文件超过上限 %.0f MB（PLATFORM_MAX_UPLOAD_MB 可调）"
                          % (MAX_UPLOAD_BYTES / 1024.0 / 1024.0)}, 413)
        except ValueError as e:
            return self._send_json({"ok": False, "error": str(e)}, 400)

        try:
            if batch:
                d = batch_dir(batch)
            else:
                batch = new_batch_id()
                d = batch_dir(batch, create=True)
        except ValueError as e:
            return self._send_json({"ok": False, "error": str(e)}, 400)

        # 数量与总量上限在服务端挡：前端能改，服务端不能信
        existing = self._batch_files(d)
        if len(existing) >= MAX_BATCH_FILES:
            return self._send_json(
                {"ok": False, "batch": batch,
                 "error": "一次最多导入 %d 个文件（当前批次已有 %d 个）"
                          % (MAX_BATCH_FILES, len(existing))}, 400)
        total = sum(os.path.getsize(os.path.join(d, n)) for n in existing)
        if total + len(data) > MAX_BATCH_BYTES:
            return self._send_json(
                {"ok": False, "batch": batch,
                 "error": "批次总大小超过 %.0f MB" % (MAX_BATCH_BYTES / 1024.0 / 1024.0)},
                413)

        path = unique_file_path(d, safe)
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError as e:
            return self._send_json(
                {"ok": False, "error": "写入上传目录失败：%s" % e}, 500)

        files = self._batch_files(d)
        return self._send_json({
            "ok": True, "batch": batch, "file": os.path.basename(path),
            "files": files, "count": len(files),
            "bytes": len(data),
            "total_bytes": total + len(data),
        })

    def _existing_tables(self, db, names):
        """目标库里已存在的同名表。

        为什么必须查：e2s 建表用的是 drop_and_create——同名表会**先删再建**，
        旧数据直接没了。页面上不提前说，用户会以为"同名就覆盖几行"。
        """
        if not db or not names or not _DB_NAME_RE.match(db):
            return []
        try:
            from plugins.e2s import _paths
            eng = _paths.load_core().make_engine(None)
        except Exception:  # noqa: BLE001
            return []
        try:
            with eng.connect() as conn:
                rows = conn.exec_driver_sql(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema=%s", (db,)).fetchall()
            have = {str(r[0]) for r in rows}
            return [n for n in names if n in have]
        except Exception:  # noqa: BLE001
            return []
        finally:
            try:
                eng.dispose()
            except Exception:  # noqa: BLE001
                pass

    def _import_preview(self, body, user):
        """POST /api/import/preview {batch, db?} → e2s inspect（只读，不建库）。"""
        try:
            target, batch, files = self._batch_target(body)
        except ValueError as e:
            return self._send_json({"ok": False, "error": str(e)}, 400)
        rel = rel_upload(target)
        # table 要一起传：单文件是指定表名、多文件是前缀。
        # 不传的话 e2s 按文件 stem 报名字，预警就会对着错的表名查（实测漏报）。
        pv_params = {"path": rel, "db": "_preview", "mode": "inspect"}
        table_param = (body.get("table") or "").strip()
        if table_param:
            pv_params["table"] = table_param
        env, _info, why = self._run_e2s(pv_params, 300)
        if env is None:
            return self._send_json({"ok": False, "error": why}, 503)
        if not env.get("ok"):
            err = env.get("error") or {}
            return self._send_json(
                {"ok": False, "batch": batch, "files": files, "path": rel,
                 "error": err.get("message") or "预检失败",
                 "code": err.get("code") or "INSPECT_FAILED",
                 "hint": err.get("hint") or ""}, 400)
        d = env.get("data") or {}
        tabs = d.get("tables") or []
        db = (body.get("db") or "").strip()
        existing = self._existing_tables(db, [t.get("name") for t in tabs])
        return self._send_json({"ok": True, "batch": batch, "files": files,
                                "path": rel, "tables": tabs,
                                "db": db, "existing_tables": existing})

    def _import_commit(self, body, user):
        """POST /api/import/commit {batch, db, table?}

        这是写操作，但**不走 Gate**：Gate 是给「模型发起、用户确认」用的；
        这里的发起人就是用户本人，点击「确认导入」即人工确认。
        仍然照常写审计，事后可追溯谁导了什么。
        """
        try:
            target, _batch, files = self._batch_target(body)
        except ValueError as e:
            return self._send_json({"ok": False, "error": str(e)}, 400)
        db = (body.get("db") or "").strip()
        if not _DB_NAME_RE.match(db):
            return self._send_json(
                {"ok": False,
                 "error": "目标库名只能用字母、数字、下划线或中文（1~64 字）"}, 400)
        table = (body.get("table") or "").strip()
        if table and not _DB_NAME_RE.match(table):
            return self._send_json(
                {"ok": False, "error": "表名只能用字母、数字、下划线或中文"}, 400)

        # 覆盖检查不能只靠预检：用户可能在预检之后改了表名。
        # 前端把预检时的表名带回来（expect_names），服务端再查一次；
        # 真要覆盖必须显式 ack_overwrite=true —— DROP 重建是不可逆的。
        expect = [str(n) for n in (body.get("expect_names") or []) if str(n).strip()]
        existing = self._existing_tables(db, expect)
        if existing and not body.get("ack_overwrite"):
            return self._send_json(
                {"ok": False, "need_ack": True, "existing_tables": existing,
                 "error": "以下表已存在，导入会 DROP 重建并丢失旧数据：%s"
                          % "、".join(existing),
                 "hint": "确认要覆盖就带 ack_overwrite=true 重新提交"}, 409)

        # 受保护表（stock-flow 主表等）是**另一道闸**：ack_overwrite 只表示
        # "我看见表已存在了"，不代表"我愿意把一个被其它系统拥有的表重建"。
        # 这里必须再要一个独立确认，否则页面上点一下覆盖就把库存状态抹了。
        try:
            from plugins.e2s import plugin as e2smod
            prot = e2smod.protected_tables()
        except Exception:  # noqa: BLE001  保护模块异常不该阻塞导入
            prot = set()
        need = sorted(n for n in (expect or ([table] if table else []))
                      if str(n).lower() in prot) if prot else []
        if need and not body.get("ack_protected"):
            return self._send_json(
                {"ok": False, "need_protected_ack": True,
                 "protected_tables": need,
                 "error": "以下表受保护（承载其它子系统的状态数据），重建会丢库存/状态：%s"
                          % "、".join(need),
                 "hint": "确认要重建就带 ack_protected=true；一般应改用增量导入或先迁移数据"}, 409)

        params = {"path": rel_upload(target), "db": db, "mode": "import"}
        if table:
            params["table"] = table
        if need:
            # 用户已二次确认受保护表 → 透传 overwrite，否则插件层还会再拦一次
            params["overwrite"] = bool(body.get("ack_protected"))
        t0 = time.time()
        env, info, why = self._run_e2s(params, IMPORT_TIMEOUT_S)
        if env is None:
            return self._send_json({"ok": False, "error": why}, 503)

        ok = bool(env.get("ok"))
        d = env.get("data") or {}
        err = env.get("error") or {}
        STORE.add_audit(None, "e2s", "import_excel", params, ok,
                        json.dumps(d if ok else err, ensure_ascii=False)[:500],
                        int((time.time() - t0) * 1000),
                        operator=(user or {}).get("id"),
                        user=user,
                        error_code="" if ok else (err.get("code") or ""))
        out = {"ok": ok, "path": params["path"], "db": db, "files": files,
               "elapsed_ms": int((time.time() - t0) * 1000)}
        if ok:
            tabs = []
            for t in (d.get("tables") or []):
                t2 = dict(t)
                # DDL 可能几千字符（几十列），截断后给页面折叠展示
                if t2.get("ddl"):
                    t2["ddl"] = str(t2["ddl"])[:4000]
                tabs.append(t2)
            out["data"] = {"tables": tabs,
                           "failed_files": d.get("failed_files") or [],
                           "catalog_path": d.get("catalog_path") or "",
                           # 知识建设结果：块数/向量数、规则生成与审核结果
                           "knowledge": d.get("knowledge") or {},
                           "rules": d.get("rules") or {},
                           "rules_path": d.get("rules_path") or ""}
            # 「路由到 SQL 生成知识库」不能只看 e2s 说写成功了——
            # 用 nl2s 自己的 loader 回读一次：它读得到，才说明生成 SQL 时真能用上。
            # （e2s 写 data/catalog/<db>，nl2s 从同一个根读；两边目录必须一致。）
            try:
                from plugins.nl2s import columns as ncols
                cat_tables = ncols.catalog_tables(opaths.CATALOG_DIR, db)
            except Exception:  # noqa: BLE001
                cat_tables = []
            out["registered"] = {
                "tables": len(cat_tables),
                "names": cat_tables[:20],
                "catalog_dir": os.path.join(opaths.CATALOG_DIR, db),
                "ok": bool(cat_tables),
            }
            # 导入成功 ≠ 马上能查：查询走的是只读账号，MySQL 只列出它有权限的库。
            # 不主动 GRANT（改权限是运维动作，不该由一次上传偷偷完成），
            # 但必须把"还差一步"说清楚，否则用户会以为导入失败了。
            try:
                from plugins.nl2s import api as nlapi
                visible = db in set(nlapi.list_databases())
            except Exception:  # noqa: BLE001
                visible = False
            out["query_ready"] = visible
            if not visible:
                ro_user = (os.environ.get("NL2S_DB_USER") or "只读账号").strip()
                out["grant_hint"] = (
                    "查询账号 %s 还看不到这个库（MySQL 只列出有权限的库）。"
                    "请用管理账号执行一次授权，然后刷新即可查询：\n"
                    "GRANT SELECT ON `%s`.* TO '%s'@'%%';\nFLUSH PRIVILEGES;"
                    % (ro_user, db, ro_user))
        else:
            out["error"] = err.get("message") or "导入失败"
            out["code"] = err.get("code") or "IMPORT_FAILED"
            out["hint"] = err.get("hint") or ""
        return self._send_json(out, 200 if ok else 400)

    # ---------------- 自学习 ----------------
    def _semantics(self, db):
        try:
            from plugins.nl2s import metrics as metricmod
            return metricmod.load(db) or {}
        except Exception:  # noqa: BLE001
            return {}

    def _prev_has_sql(self, sid):
        for m in STORE.recent_messages(sid, limit=6, role="assistant"):
            if (m.get("meta") or {}).get("sql"):
                return True
        return False

    def _last_sql_answer(self, sid, target_msg_id=None):
        """最近一条数据回答 + 它的问题原文（meta 没存 question，往前找 user 消息）。

        target_msg_id：前端「纠正这条」点的是哪条消息。以前该参数被忽略，
        点旧消息纠错会错误地作用在**最新**一条 SQL 回答上（改了 A 却纠 B）。
        给了目标就只在目标消息上纠错；没给（直接手打"纠正：…"）仍用最新一条。
        """
        msgs = STORE.recent_messages(sid, limit=20)
        try:
            target_id = int(target_msg_id) if target_msg_id not in (None, "") else None
        except (TypeError, ValueError):
            target_id = None
        q = ""
        for i, m in enumerate(msgs):
            meta = m.get("meta") or {}
            if not meta.get("sql"):
                continue
            if target_id is not None and m.get("id") != target_id:
                continue
            # recent_messages 是「新→旧」；这条 assistant 的提问在它**更旧**的一侧，
            # 即下标 > i 的消息里（离它最近的那条 user）。以前用 msgs[:i]（更新的一侧），
            # 点旧回答纠错时会取到"后来的问题"，把纠错归到错误的对象上。
            for older in msgs[i + 1:]:
                if older.get("role") == "user" and (older.get("content") or "").strip():
                    q = older["content"].strip()
                    break
            if not q:
                for newer in msgs[:i]:
                    if newer.get("role") == "user" and (newer.get("content") or "").strip():
                        q = newer["content"].strip()
                        break
            # db 解析（2026-11-21 实测 bug）：LLM 路径的消息 meta 里**没有** db 字段，
            # 以前直接 meta.get("db") → ""，知识卡的 db_name 全空，
            # 后面用空库名做 catalog 核对 → 所有表都"不存在" → 纠错永远学不成。
            db = str(meta.get("db") or "").strip()
            dec = meta.get("decision") or {}
            if not db and isinstance(dec, dict):
                db = str(((dec.get("params") or {}) if isinstance(
                    dec.get("params"), dict) else {}).get("db") or "").strip()
            if not db:
                mref = re.search(
                    r"\b(?:FROM|JOIN)\s+`?([A-Za-z0-9_\u4e00-\u9fff]+)`?\s*\.",
                    str(meta.get("sql") or ""), re.I)
                if mref:
                    db = mref.group(1)
            if not db:
                db = _db_from_text(q) or DEFAULT_DB
            known = _known_dbs()
            if known and db not in known:
                db = DEFAULT_DB if DEFAULT_DB in known else sorted(known)[0]
            return {"question": q, "sql": meta["sql"], "db": db,
                    "rows": [{"rows": meta.get("row_count") or 0}],
                    "msg_id": m.get("id")}
        return None

    def _learning_options_hint(self, db):
        """给澄清问题提供可点选项：来自语义层状态组（真实口径，不让用户打字）。"""
        try:
            sem = self._semantics(db) or {}
            groups = list((sem.get("status_groups") or {}).keys())
            labels = {"paid": "只算已付款（含发货/完成）",
                      "completed": "只算已完成",
                      "refund_done": "只算退款完成",
                      "cancelled": "只算已取消",
                      "pending": "只算待付款"}
            return [labels.get(g, "只算%s" % g) for g in groups[:4]]
        except Exception:  # noqa: BLE001
            return []

    def _learning_chat_fn(self):
        def chat_fn(msgs):
            r = ollm.chat(msgs, timeout=120)
            return (r.get("message") or {}).get("content") or ""
        return chat_fn

    def _learning_turn(self, sid, text, card, user, target_msg_id=None):
        """纠错回合：联合学习 → 澄清/候选，消息与卡片状态一起落库。"""
        # 「结果怎么展示」类诉求在知识库里没有可执行落脚点：
        # learning.py 的 SYSTEM 第 4 条明令禁止把"遇到某类问题怎么答"写成候选。
        # 以前照样走满 2 轮澄清再判 needs_human，用户白答两轮
        # （2026-11-24 线上截图：「并列时希望怎么返回？」→ 答完 → 「没学明白」）。
        # 这里第一句就说清楚，并且**不建卡**——建了也是一张永远批不掉的垃圾卡。
        if learnmod.looks_like_display_ask(text):
            msg = ("这条属于「结果怎么展示」，不是数据口径——知识库里没有可执行的"
                   "落脚点，我就不会记成规则（记了也执行不了）。\n\n"
                   "想要的效果可以直接写进问题里，例如：\n"
                   "- 「销量最高的商品，**并列的都列出来**」\n"
                   "- 「按销量取**前 10 名**」\n"
                   "这样说我会直接按你的要求查，不用走纠错。")
            STORE.add_message(sid, "assistant", msg,
                              {"kind": "learning", "learning_status": "dismissed"})
            STORE.add_audit(sid, "learning", "display_ask",
                            {"text": text}, True,
                            "展示类诉求，不进知识库", 0, user=user)
            return self._send_json({"ok": True, "reply": msg,
                                    "learning_status": "dismissed",
                                    "dismissed": True})
        if card is None:
            prev = self._last_sql_answer(sid, target_msg_id=target_msg_id)
            if not prev:
                return self._send_json(
                    {"ok": False,
                     "error": "没有可纠正的数据回答（只有查数结果能纠错）"}, 400)
            ev = {"question": prev["question"], "sql": prev["sql"],
                  "db": prev["db"], "rows": prev["rows"],
                  "correction": text, "history": [], "clarify_question": ""}
            # 用户说答案不对 → 相关缓存立即暂停命中：同 SQL 指纹 + 同表族
            # （换个问法命中的是另一条 pattern，只按指纹暂停挡不住——实测）。
            # 暂停可逆：审批通过替换 SQL 时自动清 stale。
            try:
                suppressed = learnmod.suppress_cache_family(
                    CACHE, STORE, prev["sql"], prev["db"], reason="用户纠正")
                ev["pattern_id"] = suppressed[0] if suppressed else None
                ev["suppressed"] = suppressed
                if suppressed:
                    STORE.add_audit(sid, "learning", "cache_suppress",
                                    {"patterns": suppressed,
                                     "reason": "用户纠正"}, True, "", 0, user=user)
            except Exception as e:  # noqa: BLE001  暂停失败不影响纠错
                ev["suppress_error"] = str(e)[:120]
            card_id = STORE.learning_start(sid, prev["db"], prev["question"],
                                           prev["sql"], "other", ev,
                                           created_by=(user or {}).get("id"))
            card = STORE.learning_get(card_id)
        else:
            card_id = card["id"]
            if learnmod.is_cancel(text):
                STORE.learning_update(card_id, status="rejected")
                STORE.add_message(sid, "assistant", "已取消，这条纠错不会进入知识库。",
                                  {"learning_card": card_id, "kind": "learning"})
                STORE.add_audit(sid, "learning", "cancel",
                                {"card": card_id}, True, "", 0, user=user)
                return self._send_json({"ok": True, "cancelled": True})

        ev = _load_card_evidence(card.get("evidence"))
        # db 兜底：老卡/LLM 路径卡的 db_name 可能是空串。空库名会让 catalog 核对
        # 把任何表都判成"不存在"，纠错永远学不成（2026-11-21 实测根因）。
        db_fix = str(card.get("db_name") or ev.get("db") or "").strip()
        if not db_fix:
            mref = re.search(
                r"\b(?:FROM|JOIN)\s+`?([A-Za-z0-9_\u4e00-\u9fff]+)`?\s*\.",
                str(ev.get("sql") or card.get("sql_text") or ""), re.I)
            if mref:
                db_fix = mref.group(1)
        if not db_fix:
            db_fix = _db_from_text(ev.get("question") or card.get("question")) or DEFAULT_DB
        known = _known_dbs()
        if known and db_fix not in known:
            db_fix = DEFAULT_DB if DEFAULT_DB in known else sorted(known)[0]
        if db_fix and db_fix != card.get("db_name"):
            STORE.learning_update(card_id, db_name=db_fix,
                                  evidence=json.dumps(ev, ensure_ascii=False))
            card = dict(card, db_name=db_fix)
        state = {"question": ev.get("question") or card["question"],
                 "sql": ev.get("sql") or card["sql_text"],
                 "db": card["db_name"],
                 "rows_preview": ev.get("rows") or [],
                 "correction": ev.get("correction") or "",
                 "history": ev.get("history") or [],
                 "clarify_question": ev.get("clarify_question") or "",
                 "semantics": self._semantics(card["db_name"])}

        # 引用核对必须用真实 catalog 白名单；**读不到时传 None（跳过核对）**，
        # 不能传空集合——空集合会把任何候选都判成「表不存在」，纠正永远到不了审批。
        try:
            from plugins.nl2s import columns as ncols
            _tables = set(ncols.catalog_tables(opaths.CATALOG_DIR,
                                               card["db_name"]) or [])
            if not _tables:
                _tables, _columns_of = None, None
            else:
                def _columns_of(t, _db=card["db_name"]):
                    return set(ncols.table_columns(opaths.CATALOG_DIR, _db, t) or [])
        except Exception:  # noqa: BLE001  catalog 读不到：analyze 跳过核对，审批环节还会再核
            _tables, _columns_of = None, None

        schema_hint = None
        if _tables and _columns_of:
            schema_hint = {}
            for t in sorted(_tables)[:12]:
                schema_hint[t] = sorted(_columns_of(t))[:14]
        out = learnmod.analyze(state, self._learning_chat_fn(),
                               tables=_tables, columns_of=_columns_of,
                               options_hint=self._learning_options_hint(card["db_name"]),
                               schema_hint=schema_hint)

        # 同一个澄清问题不要连问两遍：连续两轮问同一件事说明没学会，直接转人工，
        # 并用人话说清楚（不再把内部规则原文怼给用户）。
        newq = (out.get("clarify") or {}).get("question")
        repeat = bool(newq and ev.get("clarify_question")
                      and newq.strip() == str(ev["clarify_question"]).strip())
        force_human = False
        if repeat:
            out["clarify"] = None
            out["reply"] = ("这条纠正我连续两次都理解成同一个问题，先停在这里，"
                            "避免继续追问打扰你。")
            out["refs_error"] = out.get("refs_error") or "连续澄清未收敛"
            force_human = True

        # 澄清轮次管理：最多 ROUNDS_MAX 轮，学不明白就转人工
        rounds = int(card.get("rounds") or 0)
        status = "clarifying"
        note = ""
        if out.get("clarify"):
            rounds += 1
            ev["clarify_question"] = out["clarify"]["question"]
            if rounds >= learnmod.ROUNDS_MAX:
                status = "needs_human"
                note = "已达澄清上限"
        if force_human:
            status = "needs_human"
            note = note or "连续澄清未收敛"
            rounds = max(rounds, learnmod.ROUNDS_MAX)
        if out.get("card"):
            ev["tables"] = out["card"].get("tables") or []
            ev["columns"] = out["card"].get("columns") or []
            status = "pending"
            # ---- 自我纠正：按候选规则改写历史 SQL 并重跑 ----
            fix = learnmod.attempt_fix(
                ev.get("sql") or card["sql_text"], out["card"]["text"],
                card["db_name"], self._learning_chat_fn(), None)
            out["fix"] = {"ok": fix["ok"], "error": fix["error"],
                          "row_count": fix["row_count"]}
            if fix["ok"] and fix["sql"]:
                ev["fixed_sql"] = fix["sql"]
                ev["fixed_rows"] = fix["rows"]
                out["reply"] += (
                    "\n\n**已按规则改写并重新执行**（共 %d 行，预览前 5 行）：%s"
                    % (fix["row_count"], _learning_preview_md(fix["rows"])))
            elif fix["error"]:
                out["reply"] += "\n\n（自动改写未成功：%s——规则已记录，人工复核后生效。）" % fix["error"]
            conflict = 1 if out["card"].get("kind") == "metric" else 0
            STORE.learning_update(card_id, status=status, rounds=rounds,
                                  kind=out["card"].get("kind") or "rule",
                                  text=out["card"].get("text") or "",
                                  category=out.get("category") or "",
                                  evidence=json.dumps(ev, ensure_ascii=False),
                                  conflict=conflict)
            STORE.add_audit(sid, "learning", "candidate",
                            {"card": card_id, "kind": out["card"].get("kind")},
                            True, out["card"].get("text") or "", 0, user=user)
        else:
            if status == "clarifying":
                ev["history"] = ev.get("history") or []
                ev["history"].append({"q": ev.get("clarify_question") or "",
                                      "a": text if card["status"] == "clarifying"
                                      and card_id != (card.get("id") if card else None)
                                      else text})
            STORE.learning_update(card_id, status=status, rounds=rounds,
                                  category=out.get("category") or "",
                                  evidence=json.dumps(ev, ensure_ascii=False))
            if status == "needs_human":
                STORE.add_audit(sid, "learning", "needs_human",
                                {"card": card_id}, True, note or out.get("diagnosis"),
                                0, user=user)

        reply = out.get("reply") or "这条纠错已记录，待人工补充口径。"
        clarify_info = out.get("clarify") or {}
        if status == "needs_human":
            # 转人工时给一句人话，并明确"不会自动进知识库"+ 退出方式。
            # 以前直接把内部澄清问句当终态回复，用户看不懂也退不出去（截图实测）。
            why = out.get("refs_error") or ""
            clarify_info = {}
            out["clarify"] = None
            reply = ("这条纠错暂时没学明白%s。已转人工补充口径，**不会自动进知识库**。\n\n"
                     "你可以直接说具体口径，例如「销售额只算已完成订单」「按销量取前 5」；"
                     "或输入「取消」退出这条纠错。"
                     % (("（%s）" % why) if why and why not in ("service", "parse", "meta_rule") else ""))
        if ev.get("suppressed"):
            reply += ("\n\n（已暂停 %d 条相关缓存，同类问题会重新生成而不是返回旧答案；"
                      "审批通过后用修正 SQL 恢复。）" % len(ev["suppressed"]))
        meta = {"learning_card": card_id, "kind": "learning",
                "learning_status": status}
        if clarify_info.get("options"):
            opts = [str(x) for x in clarify_info["options"]][:8]
            if "取消" not in opts:
                opts.append("取消")
            clarify_info["options"] = opts
            meta["learning_options"] = opts
        if clarify_info.get("question"):
            meta["learning_question"] = clarify_info["question"]
        STORE.add_message(sid, "assistant", reply, meta)
        STORE.add_audit(sid, "learning", "turn",
                        {"card": card_id, "status": status,
                         "category": out.get("category")},
                        True, out.get("diagnosis") or "", 0, user=user)
        return self._send_json({"ok": True, "reply": reply,
                                "learning_card": card_id,
                                "learning_status": status,
                                "learning_clarify": (clarify_info or None)})

    def _learning_approve(self, body, user):
        """审批：approve=核对引用后写入向量库；reject=驳回。"""
        try:
            card_id = int(body.get("card_id") or 0)
        except (TypeError, ValueError):
            return self._send_json({"ok": False, "error": "card_id 非法"}, 400)
        # decision 必须先取再判：此前在 needs_human 分支里先用后赋值，
        # 审批「需人工补充口径」的卡片会抛 UnboundLocalError → 500（用户体验：按钮无反应/报内部错误）。
        decision = (body.get("decision") or "").strip().lower()
        if decision not in ("approve", "reject"):
            return self._send_json({"ok": False, "error": "decision 必须是 approve/reject"},
                                   400)
        card = STORE.learning_get(card_id)
        if not card or card["status"] not in ("pending", "needs_human"):
            return self._send_json(
                {"ok": False, "error": "知识卡不存在或不在待审批状态"}, 409)
        if card["status"] == "needs_human" and decision == "approve":
            return self._send_json(
                {"ok": False,
                 "error": "该卡澄清失败没有候选内容，只能驳回或人工改写口径后重新导入"},
                409)
        if decision == "reject":
            STORE.learning_update(card_id, status="rejected",
                                  updated_by=(user or {}).get("id"))
            STORE.add_audit(None, "learning", "reject", {"card": card_id},
                            True, "", 0, user=user)
            return self._send_json({"ok": True, "decision": "reject"})

        ev = _load_card_evidence(card.get("evidence"))
        db = card["db_name"]
        try:
            from plugins.nl2s import columns as ncols
            tables = set(ncols.catalog_tables(opaths.CATALOG_DIR, db) or [])
        except Exception:  # noqa: BLE001
            tables = set()
        cand = {"kind": card["kind"], "text": card["text"],
                "tables": [learnmod._norm_ref(x, db, tables)
                           for x in (ev.get("tables") or [])],
                "columns": [learnmod._norm_ref(x, db, tables)
                            for x in (ev.get("columns") or [])]}
        try:
            def columns_of(t):
                # table_columns 返回的是字段名字符串列表，不是 dict 列表
                # （2026-11-21 实测：以前这里 c.get("name") 直接 AttributeError，
                # 导致审批永远 409「catalog 校验失败」，知识卡批不了）。
                return set(ncols.table_columns(opaths.CATALOG_DIR, db, t) or [])
            why = learnmod.refs_error(cand, set(tables), columns_of)
        except Exception as e:  # noqa: BLE001
            why = "catalog 校验失败：%s" % e
        if why:
            return self._send_json(
                {"ok": False, "error": "规则引用无法核对：%s" % why}, 409)

        kind = "metric" if card["kind"] == "metric" else "rule"
        chunk = {"kind": kind, "table_name": "",
                 "heading": "card:%d" % card_id,
                 "text": "%s（涉及 %s）" % (card["text"],
                                           "、".join(cand["tables"]) or "全库"),
                 "payload": json.dumps({"card": card_id,
                                        "question": card["question"],
                                        "sql": card["sql_text"],
                                        "by": (user or {}).get("id")},
                                       ensure_ascii=False)}
        chunk_err = ""
        try:
            from pluginlib.schema_store import SchemaStore, embed_available
            st = SchemaStore()
            try:
                stat = st.upsert(db, [chunk], do_embed=embed_available())
            finally:
                st.close()
        except Exception as e:  # noqa: BLE001
            stat = {}
            chunk_err = "%s: %s" % (type(e).__name__, e)

        STORE.learning_update(card_id, status="confirmed",
                              updated_by=(user or {}).get("id"))
        if chunk_err:
            # 写向量库失败时不要把卡标成 confirmed：那会让审批面板里直接消失，
            # 用户看到"失败"却找不到可重试的条目（2026-11-21 UX 实测）。
            STORE.learning_update(card_id, status="pending",
                                  updated_by=(user or {}).get("id"))
        # ---- 知识沉淀变更：快照 → 转正 → 整族修复，全程留可回退的流水 ----
        # 一次审批 = 一个 batch_id；回退按 batch 整批退，也可按单条 log 退。
        import uuid
        from platform_app.qcache import sql_fingerprint
        batch_id = "batch_" + uuid.uuid4().hex[:12]
        actor_id = (user or {}).get("id") or ""
        replaced = 0
        main_promote_failed = False
        family_fix = {"attempted": 0, "fixed": 0, "failed": 0, "noop": 0,
                      "details": []}

        def _promote(pid, new_sql, action, detail=""):
            """转正一条 pattern：走 store 的唯一入口（CAS + 流水，同一事务）。

            为什么不再在这里拼"快照→写库→再快照→写日志"：
            那是四次独立提交，日志写失败会留下"改了 SQL 但没有流水"的 pattern，
            永远无法回退；并发审批也可能让 before/after 快照错位。
            """
            STORE.apply_pattern_change(
                int(pid), new_sql, sql_fingerprint(new_sql), action, batch_id,
                card_id, actor_id, detail=detail)

        if not chunk_err and ev.get("fixed_sql") and ev.get("pattern_id"):
            # 主 pattern：用户直接纠错的那一条，用已验证的 fixed_sql 原地替换
            try:
                _promote(int(ev["pattern_id"]), ev["fixed_sql"], "approve",
                         "主 pattern：审批通过替换")
                replaced = 1
            except Exception as e:  # noqa: BLE001
                main_promote_failed = True
                STORE.add_audit(None, "learning", "pattern_replace_fail",
                                {"card": card_id, "pattern": ev.get("pattern_id")},
                                False, str(e)[:160], 0, user=user,
                                error_code="PATTERN_REPLACE_FAILED")

            # 整族：被 suppress_cache_family 连带挂起的其他 pattern。
            # 用同一条已验证规则让 LLM 各改一次，重跑通过的才转正（安全侧）。
            try:
                suppressed = [int(x) for x in (ev.get("suppressed") or [])
                              if str(x).isdigit() and int(x) != int(ev["pattern_id"])]
                if suppressed:
                    fam = learnmod.attempt_family_fix(
                        # 按 id 精确取：不能用 list_query_patterns（默认 LIMIT 500
                        # 且按 hit_count 排序），否则库内超过 500 条时
                        # 整族修复会 attempted=0 静默空转（审查 P0-2）。
                        STORE.get_patterns_by_ids(suppressed),
                        (card.get("text") or ""), db, self._learning_chat_fn(),
                        limit=int(os.environ.get("PLATFORM_FAMILY_FIX_LIMIT", "5")),
                        apply_fn=lambda pid, sql: _promote(
                            pid, sql, "family_fix", "整族修复：规则改写后重跑通过"))
                    family_fix = fam
                    # 每条结果（含失败）都记一笔，失败的保持 stale 不转正
                    for it in fam.get("details", []):
                        if not it.get("ok"):
                            before = STORE.get_pattern_snapshot(it["id"])
                            STORE.log_pattern_change(
                                batch_id, card_id, it["id"], "family_fix",
                                actor_id, before=before, after=before, ok=False,
                                detail=("整族修复未通过，保持 stale：%s"
                                        % (it.get("error") or ""))[:500])
            except Exception as e:  # noqa: BLE001  整族失败不影响主审批结果
                STORE.add_audit(None, "learning", "family_fix_fail",
                                {"card": card_id, "suppressed": ev.get("suppressed")},
                                False, str(e)[:160], 0, user=user,
                                error_code="FAMILY_FIX_FAILED")

        # ---- 审批后 stale 清理（2026-11-23 拍板）----
        # 规则卡已进向量库（慢路径 RAG 兜底），没转正的 stale 族员是死重：
        # 硬删。chunk_err 时不删——那时规则卡没进库，stale 是唯一防线。
        retired_ids = []
        if not chunk_err:
            retired_ids = learnmod.retire_unpromoted_patterns(
                STORE, ev, replaced, family_fix,
                main_promote_failed=main_promote_failed, chunk_err=chunk_err)
            if retired_ids:
                STORE.add_audit(None, "learning", "family_retire",
                                {"card": card_id, "batch_id": batch_id,
                                 "retired": len(retired_ids), "ids": retired_ids},
                                True, "", 0, user=user)

        STORE.add_audit(None, "learning", "approve",
                        {"card": card_id, "kind": kind, "db": db,
                         "batch_id": batch_id, "family_fixed": family_fix.get("fixed", 0)},
                        not chunk_err,
                        json.dumps(stat, ensure_ascii=False)[:400] if stat
                        else chunk_err,
                        0, user=user,
                        error_code="" if not chunk_err else "KB_WRITE_FAILED")
        out = {"ok": not chunk_err, "decision": "approve", "chunk_stat": stat,
               "pattern_replaced": replaced, "batch_id": batch_id,
               "family_fix": family_fix, "family_retired": len(retired_ids)}
        if chunk_err:
            out["error"] = ("审批未生效：写入向量库失败（%s）。知识卡已保留在待审批，"
                            "可稍后重试或先「重建知识库」。" % chunk_err)
        return self._send_json(out, 200 if not chunk_err else 500)

    def _learning_rollback(self, body, user):
        """回退知识沉淀：按 batch_id 整批退，或按 log_id 单条退。

        **仅运维/脚本使用（无前端入口）**。撤销一次审批的正确动作是
        `/api/learning/withdraw`（删知识卡 + 失效沉淀），不是写回旧 SQL——
        回退只动 query_pattern，退不掉向量库里的规则块，退完慢路径仍按
        旧卡生成，两个真源会打架。

        幂等与冲突都由 store 层的印记/版本判断（revert_pattern_change）：
          - 回退过的记录 reverted=1，再退走 skipped，不会重复写；
          - 期间被别人改过的记录版本不一致，走 conflicts，不盲覆盖。
        不要再回到"查 list_pattern_changes + detail 字符串前缀"：
        那是审查里的 P0-1，log#1 会被 log#12 命中，静默跳过还返回成功。
        """
        batch_id = (body.get("batch_id") or "").strip()
        log_id = body.get("log_id")
        if not batch_id and not log_id:
            return self._send_json(
                {"ok": False, "error": "必须传 batch_id 或 log_id"}, 400)
        if log_id:
            try:
                targets = [int(log_id)]
            except (TypeError, ValueError):
                return self._send_json({"ok": False, "error": "log_id 非法"}, 400)
        else:
            rows = STORE.list_pattern_changes(batch_id=batch_id, limit=500)
            targets = [r["id"] for r in rows
                       if r.get("action") in ("approve", "family_fix")
                       and r.get("ok") and not r.get("reverted")]
            if not targets:
                # 批次的变更是"全都退过了"还是"根本不存在"，要分开回：
                # 前者是幂等成功（重复点回退不该报错），后者才是 409。
                reverted_already = [r["id"] for r in rows
                                    if r.get("action") in ("approve", "family_fix")
                                    and r.get("ok")]
                if reverted_already:
                    return self._send_json(
                        {"ok": True, "restored": [], "count": 0,
                         "skipped": len(reverted_already), "conflicts": []})
                return self._send_json(
                    {"ok": False,
                     "error": "没有可回退的变更（可能已回退或不存在）"}, 409)
        actor = (user or {}).get("id") or ""
        done, skipped, conflicts, missing = [], 0, [], []
        # 倒序回退：后改的先退，避免前一条的 before 覆盖后一条的结果
        for lid in sorted(targets, reverse=True):
            res = STORE.revert_pattern_change(lid, actor)
            if res.get("ok"):
                done.append(res.get("pattern_id"))
            elif res.get("reason") == "conflict":
                # 不是错误：期间有人改过这一条，回退旧变更不能覆盖新变更
                conflicts.append({"log": lid, "pattern": res.get("pattern_id")})
            elif res.get("reason") in ("already_reverted", "not_reversible"):
                skipped += 1
            else:
                missing.append(lid)
                STORE.add_audit(None, "learning", "rollback_fail",
                                {"log": lid, "pattern": res.get("pattern_id")},
                                False, res.get("reason") or "", 0, user=user,
                                error_code="ROLLBACK_FAILED")
        STORE.add_audit(None, "learning", "rollback",
                        {"batch_id": batch_id, "log_id": log_id,
                         "restored": done, "skipped": skipped,
                         "conflicts": [c["log"] for c in conflicts],
                         "missing": missing},
                        not conflicts and not missing, "", 0, user=user)
        out = {"ok": not missing, "restored": done, "count": len(done),
               "skipped": skipped, "conflicts": conflicts,
               "deprecated": True,
               "deprecated_hint": ("回退仅保留给运维/脚本；撤销一次审批请用 "
                                   "POST /api/learning/withdraw（删知识卡）")}
        if missing:
            out["missing"] = missing
            out["error"] = ("%d 条变更对应的沉淀已被清理（硬删/老化），"
                            "无法回退；撤销整张知识卡请用「撤回知识卡」"
                            % len(missing))
        # 单条回退时 log 不存在 / 不是可回退类型：这不是"成功但没做事"，要报 409。
        # 部分成功同样报 409：以前 missing 也返回 200+ok=true，前端会显示
        # "回退成功"，而实际有几条永远退不回来（硬删后只剩流水快照）。
        if not done and not conflicts and missing:
            out["ok"] = False
            out["error"] = "没有可回退的变更（不存在或不可回退）"
            return self._send_json(out, 409)
        return self._send_json(out, 409 if missing else 200)

    def _learning_withdraw(self, body, user):
        """POST /api/learning/withdraw {card_id, reason?}

        撤回一张已审批的知识卡。语义见 learning.withdraw_card：
        删向量块 → 沉淀置失效 → 消费变更流水 → 卡置 withdrawn。
        """
        try:
            card_id = int(body.get("card_id") or 0)
        except (TypeError, ValueError):
            return self._send_json({"ok": False, "error": "card_id 非法"}, 400)
        card = STORE.learning_get(card_id)
        if not card:
            return self._send_json({"ok": False, "error": "知识卡不存在"}, 404)
        out = learnmod.withdraw_card(
            STORE, card, actor=(user or {}).get("id") or "",
            reason=(body.get("reason") or "").strip())
        return self._send_json(out, 200 if out.get("ok") else 409)

    # ---------------- 知识库重建（不动数据） ----------------
    def _knowledge_stats(self):
        try:
            from pluginlib.schema_store import SchemaStore
            st = SchemaStore()
            try:
                return st.stats()
            finally:
                st.close()
        except Exception as e:  # noqa: BLE001
            return [{"db_name": "", "kind": "error", "n": 0,
                     "no_vec": 0, "detail": str(e)[:120]}]

    def _knowledge_rebuild(self, body, user):
        """从现有 catalog + 实时结构重建某库的知识块。

        与导入的区别：**不写库、不重灌数据、不重生成中文说明**——
        只是把"现在结构/口径是什么样"重新切成块入向量库。
        给 excel_import 这种"没走过导入、没有向量知识"的主库用。
        """
        db = (body.get("db") or "").strip()
        if not _DB_NAME_RE.match(db):
            return self._send_json({"ok": False, "error": "库名非法"}, 400)
        cat_dir = os.path.join(opaths.CATALOG_DIR, db, "_index.json")
        if not os.path.isfile(cat_dir):
            return self._send_json(
                {"ok": False, "error": "该库没有 catalog（先导入或先建目录）"}, 404)
        try:
            with open(cat_dir, encoding="utf-8") as f:
                index = json.load(f)
        except (OSError, ValueError) as e:
            return self._send_json({"ok": False, "error": "索引读取失败：%s" % e}, 500)

        t0 = time.time()
        semantics = self._semantics(db)
        try:
            chunks_n, stat = learnmod.rebuild_knowledge(
                db, opaths.CATALOG_DIR, semantics)
        except Exception as e:  # noqa: BLE001
            return self._send_json(
                {"ok": False, "error": "重建失败：%s" % e}, 500)
        if not chunks_n:
            return self._send_json({"ok": False, "error": "没有可入库的知识块"}, 400)

        out_err = ""
        if (stat or {}).get("embed_error"):
            out_err = ""     # Ollama 不可用不算失败，块已入库（降级）
        STORE.add_audit(None, "learning", "knowledge_rebuild",
                        {"db": db}, True,
                        json.dumps(stat, ensure_ascii=False)[:400],
                        int((time.time() - t0) * 1000), user=user)
        out = {"ok": True, "chunks": chunks_n, "stat": stat,
               "elapsed_ms": int((time.time() - t0) * 1000)}
        if out_err:
            out["error"] = "写入向量库失败：%s" % out_err
        return self._send_json(out, 200 if not out_err else 500)

    # ------------------------------------------------------------ 导出
    def _export_xlsx(self, qs):
        """GET /api/export/xlsx?sid=<会话>&mid=<消息id>

        把某条回答背后的查询结果导出成 .xlsx。

        设计取舍
        --------
        - **重跑 SQL 而不是缓存结果行**：messages.meta 只存 sql/db/row_count，
          没存整份数据。导出是低频动作，重跑一次的成本远低于把每轮结果都
          持久化（那会让列表接口和 sqlite 一起变慢）。
        - **取数上限走 MAX_FETCH_ROWS(1000)**：超过时在文件里明确写"实际更多"，
          不能悄悄只给 1000 行就说这是全部——和页面上"截断必须可见"是同一条原则。
        - **只导出本人能看的会话**：复用附件/审计同一套归属校验，避免"知道
          mid 就能下别人数据"。
        """
        user = self._require_user()
        if not user:
            return self._send_json({"ok": False, "error": "未登录"}, 401)

        sid = (qs.get("sid") or [""])[0].strip()
        mid = (qs.get("mid") or [""])[0].strip()
        if not sid or not mid:
            return self._send_json(
                {"ok": False, "error": "缺少参数 sid / mid"}, 400)

        # 归属校验：会话必须属于当前用户（boss 放行，与 _owns_pending 一致）
        owner = STORE.session_owner(sid)
        if owner is not None and owner != user.get("id") \
                and user.get("role") != "boss":
            return self._send_json(
                {"ok": False, "error": "这条会话不属于你，无法导出"}, 403)

        row = STORE.get_message(sid, mid)
        if not row:
            return self._send_json(
                {"ok": False, "error": "消息不存在或已被清理"}, 404)

        meta = row.get("meta") or {}
        sql = (meta.get("sql") or "").strip()
        db = (meta.get("db") or "").strip() or DEFAULT_DB
        if not sql:
            return self._send_json(
                {"ok": False, "error": "这条回答没有可导出的查询结果"}, 400)
        if not rbacmod.can_use_db(user.get("role"), db):
            return self._send_json(
                {"ok": False, "error": "你的角色不能访问库 `%s`" % db}, 403)

        from plugins.nl2s import api as nlapi
        # 多取 1 行探测"是否还有更多"，这样声明才有依据
        want = nlapi.DEFAULT_MAX_ROWS * 10          # 1000 = MAX_FETCH_ROWS
        try:
            rows, cols, err = nlapi.guard_and_execute(
                sql, db, max_rows=want, extra_dbs=nlapi.extra_dbs())
        except Exception as e:  # noqa: BLE001
            return self._send_json(
                {"ok": False, "error": "重新执行查询失败：%s" % e}, 500)
        if err:
            return self._send_json(
                {"ok": False, "error": "查询失败：%s" % err}, 400)

        rows = rows or []
        cols = list(cols or (list(rows[0].keys()) if rows else []))
        more = len(rows) >= want
        if more:
            rows = rows[:want]

        blob = _build_xlsx(rows, cols, sql=sql, db=db,
                           question=meta.get("question") or "",
                           truncated=more, row_limit=want,
                           generated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        if not blob:
            return self._send_json(
                {"ok": False,
                 "error": "服务器缺少 openpyxl，无法生成 Excel"}, 501)

        # 文件名带上标题：下载下来一眼知道这是哪个对话的哪次查询。
        # 优先级：会话标题 > 本条提问 > 兜底"查询结果"。
        # 会话标题是占位符（"新会话"等）时不算数，否则下十个文件全叫"新会话_..."。
        sess = STORE.get_session(sid) or {}
        title = _safe_filename(sess.get("title"))
        if not title or sess.get("title") in storemod.SESSION_TITLE_PLACEHOLDERS:
            title = _safe_filename(meta.get("question"))
        if not title:
            title = "查询结果"
        fn = "%s_%s.xlsx" % (title, time.strftime("%Y%m%d_%H%M%S"))
        quoted = quote(fn.encode("utf-8"))
        body = blob
        self.send_response(200)
        self.send_header(
            "Content-Type",
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # filename* 给中文名，filename 给不认 RFC5987 的老客户端兜底
        self.send_header("Content-Disposition",
                         "attachment; filename=\"export.xlsx\"; "
                         "filename*=UTF-8''%s" % quoted)
        self.end_headers()
        self.wfile.write(body)

        STORE.add_audit(sid, meta.get("plugin") or "nl2s", "export_xlsx",
                        {"question": meta.get("question"), "db": db,
                         "rows": len(rows), "truncated": more},
                        True, "导出 %d 行" % len(rows), 0, user=user)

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

    def _send_text(self, text, content_type="text/plain; charset=utf-8",
                   filename=None):
        body = (text or "").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % filename)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location, headers=None):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for k, v in (headers or []):
            self.send_header(k, v)
        self.end_headers()

    def _send_html(self, html):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        # 前端改动后用户刷新即生效，避免浏览器拿旧页面
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _internal_error(self, where, exc):
        """500 只回一个错误号，堆栈进服务日志。

        审计 P2：以前把 traceback 回给前端，泄露绝对路径、SQL、配置线索。
        排障时用 err_id 去日志里对，不影响定位。
        """
        eid = uuid.uuid4().hex[:8]
        sys.stderr.write("[500] %s err_id=%s %s\n%s\n"
                         % (where, eid, exc, traceback.format_exc()))
        return self._send_json({"ok": False, "error": "服务内部错误",
                                "err_id": eid}, 500)

    def _body(self):
        """读 JSON 请求体，带大小上限。

        以前 `Content-Length` 无上限，一个大 body 就能打满内存；
        而且 `_body()` 在 try 之外，非法长度会抛到 handler 外面只留 stderr。
        现在：类型/范围校验 + 上限 + 长度完整性校验，调用方统一转 400/413。
        """
        raw = self.headers.get("Content-Length") or "0"
        try:
            n = int(raw)
        except (TypeError, ValueError):
            raise ValueError("非法的 Content-Length")
        if n < 0:
            raise ValueError("非法的 Content-Length")
        if n > MAX_BODY_BYTES:
            raise OverflowError(n)
        if not n:
            return {}
        # 浏览器跨站表单/文本请求带不上 application/json；强制 JSON 能把
        # 绝大多数 CSRF 挡在进入业务逻辑之前（平台审查 S-04）。
        # 没有 Content-Type 的脚本请求放行（curl/内网调用），由 Origin 校验兜底。
        ct = (self.headers.get("Content-Type") or "").strip().lower()
        if ct and "application/json" not in ct:
            raise ValueError("Content-Type 必须是 application/json")
        data = self.rfile.read(n)
        if data is None or len(data) != n:
            raise ValueError("请求体不完整")
        obj = json.loads(data.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return obj

    def _cross_site(self):
        """POST/DELETE 的同源校验（CSRF 兜底）。

        SameSite=Strict 已经挡住大多数跨站表单，但它对"同站子域"无效，
        旧浏览器也可能不认。这里再看 Origin（没有就退到 Referer）：
        带了且 host 不一致 -> 拒绝。

        2026-11-21 平台审查 S-04 收紧：
          - `Origin: null`（沙箱 iframe）以前 netloc 为空被放行 → 现在拒绝；
          - 以前按 host 名比较、忽略端口（同主机异端口也被放行）→ 现在比 netloc；
          - 没有 Origin/Referer 的脚本请求仍放行（内网 CLI 场景），
            真正的鉴权由服务端会话保证。
        """
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        if not origin:
            return False
        try:
            parsed = urlparse(origin)
        except Exception:  # noqa: BLE001
            return True
        if (parsed.scheme or "").lower() not in ("http", "https"):
            return True
        netloc = (parsed.netloc or "").strip().lower()
        if not netloc:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        return netloc != host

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
                 ("/api/stats/", "dashboard"), ("/api/saved", "saved"),
                 ("/api/import/", "import"))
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
            if path == "/quick":
                # 书签式快捷登录：/quick?role=boss 直接进（本机 + 演示开关）。
                # 只是把“点角色”变成可收藏的链接，鉴权模型不变。
                # 2026-11-21 平台审查 S-03：加 Host 白名单 + 反代/跨站拒绝。
                ok, why = demo_host_ok(self.headers, self.client_address[0])
                if not ok:
                    return self._redirect("/?login=1")
                role = (qs.get("role") or [""])[0].strip().lower()
                uid = ROLE_USERS.get(role) or ""
                u2 = STORE.get_user(uid) if uid else None
                if not u2:
                    return self._redirect("/?login=1")
                token = STORE.create_web_session(u2["id"])
                STORE.add_audit(None, "-", "login_demo",
                                {"user_id": u2["id"], "role": u2.get("role")},
                                True, "书签快捷登录", 0, user=u2)
                return self._redirect("/", headers=[
                    ("Set-Cookie", authmod.cookie_header(token))])
            # GET /api/export/xlsx?sid=<会话>&mid=<消息id>
            # 把某条回答背后的查询结果导出成 Excel。
            # 为什么要重跑 SQL：消息表只存 meta（sql/db/行数），不存整份结果行
            # ——100 行的宽表塞进 sqlite 会拖慢每个列表接口。导出是低频操作，
            # 重跑一次比长期存一份更划算；代价是"导出时数据可能已变"，
            # 所以导出文件里会写明生成时间与原始 SQL。
            if path == "/api/export/xlsx":
                return self._export_xlsx(qs)

            if path == "/api/health":
                mans, probs = oreg.load(opaths.PLUGINS_ROOT)
                # 熔断状态挂在这里：运维探活 + 前端可以据此显示"AI 降级中"横幅。
                # 本接口不需要登录，也不含敏感信息（只有开关状态与倒计时）。
                return self._send_json({"ok": True, "plugins": sorted(mans),
                                        "problems": probs,
                                        "write_plugins": sorted(gatemod.WRITE_PLUGINS),
                                        "llm": ollm.breaker_status()})
            # 登录页需要账号列表，只给"选谁"的最小字段。
            # 以前返回 id/name/dept/role，等于把组织架构给未登录访客（审计 P2）。
            if path == "/api/users":
                return self._send_json({"users": [
                    {"id": u.get("id"), "name": u.get("name")}
                    for u in STORE.list_users()]})
            user = self._require_user()
            if not user:
                return
            if not self._allowed_page(user, path):
                return self._send_json({"ok": False, "error": "当前角色无权访问该页面"}, 403)
            if path == "/api/sessions":
                # boss 可看全部（审计视角），其他角色只看自己的
                return self._send_json({"sessions": STORE.list_sessions(
                    user_id=None if user.get("role") == "boss" else user["id"])})
            parts = [x for x in path.split("/") if x]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions" \
                    and parts[3] in ("export", "traces"):
                sid, kind = parts[2], parts[3]
                if not self._can_access_session(sid, user):
                    return self._send_json({"ok": False, "error": "无权访问该会话"}, 403)
                if kind == "traces":
                    return self._send_json({"session_id": sid,
                                            "traces": STORE.list_turn_traces(sid)})
                fmt = (qs.get("format") or ["md"])[0].lower()
                if fmt == "jsonl":
                    text, filename = transcript.export_jsonl(STORE, sid)
                    return self._send_text(text, "application/x-ndjson; charset=utf-8",
                                           filename)
                text, filename = transcript.export_markdown(STORE, sid)
                return self._send_text(text, "text/markdown; charset=utf-8", filename)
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
                # 2026-11-21 平台审查 S-06：非 boss 只能看自己会话的审计，
                # 否则运营能看到老板的问题原文与 SQL。
                viewer = None if user.get("role") == "boss" else user
                return self._send_json({"audit": STORE.list_audit(viewer_user=viewer)})
            if path == "/api/dbs":
                return self._send_json(_dbs_payload(user.get("role")))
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
            if path == "/api/learning/pending":
                if user.get("role") not in ("boss", "ops"):
                    return self._send_json(
                        {"ok": False, "error": "仅 boss/ops 可审批知识卡"}, 403)
                return self._send_json({"ok": True,
                                        "items": STORE.learning_pending()})
            if path == "/api/learning/confirmed":
                # 撤回知识卡的数据源（UI 重设计时接：列表 + 撤回按钮）
                if user.get("role") not in ("boss", "ops"):
                    return self._send_json(
                        {"ok": False, "error": "仅 boss/ops 可查看已审批知识卡"}, 403)
                return self._send_json({"ok": True,
                                        "items": STORE.learning_confirmed()})
            if path == "/api/learning/changes":
                if user.get("role") not in ("boss", "ops"):
                    return self._send_json(
                        {"ok": False, "error": "仅 boss/ops 可查看变更流水"}, 403)
                def _qsint(k):
                    try:
                        return int((qs.get(k) or [None])[0])
                    except (TypeError, ValueError):
                        return None
                return self._send_json({"ok": True, "items":
                    STORE.list_pattern_changes(
                        batch_id=(qs.get("batch_id") or [None])[0],
                        card_id=_qsint("card_id"), pid=_qsint("pattern_id"),
                        limit=min(500, max(1, _qsint("limit") or 100)))})
            if path == "/api/knowledge/stats":
                return self._send_json({"ok": True,
                                        "items": self._knowledge_stats()})
            if path == "/api/kb/patterns":
                db = (qs.get("db") or [None])[0]
                # 非 boss 只看本角色沉淀（2026-11-21 平台审查 S-06）
                # 2026-11-26（P0-3c）：缓存行 scope 存权限摘要，过滤也要用摘要
                scope = (None if user.get("role") == "boss"
                         else qcache.authz_scope_hash(user.get("role")))
                items = STORE.top_patterns(30, scope=scope)
                if db:
                    items = [x for x in items if (x.get("db") or "") == db]
                return self._send_json({"items": items, "db": db})
            if path == "/api/kb/stats":
                days = int((qs.get("days") or ["30"])[0])
                return self._send_json(STORE.cache_stats(days))
            if path == "/api/kb/lookup":
                q = (qs.get("q") or [""])[0]
                # scope 必须带：不带就跨角色可见别人的沉淀（审计 P2）
                pat, how = CACHE.lookup(q, None, scope=user.get("role"))
                return self._send_json({"hit": bool(pat), "matched_by": how,
                                        "pattern": pat})
            if path == "/api/kb/candidates":
                days = int((qs.get("days") or ["30"])[0])
                return self._send_json({"items": _kb_candidates(
                    days, scope=user.get("role"))})
            if path == "/api/kb/harvest":
                # 采集监控是老板专享（HARVEST_MONITOR.md）；kb 页面前缀
                # 不能把只读页面升级成管理面（2026-11-21 平台审查 S-06）。
                if user.get("role") != "boss":
                    return self._send_json(
                        {"ok": False, "error": "采集监控仅老板可见"}, 403)
                days = int((qs.get("days") or ["7"])[0])
                return self._send_json(STORE.harvest_stats(days))
            return self._send_json({"ok": False, "error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            return self._internal_error("GET " + path, e)

    # ---------------- POST ----------------
    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        # 上传走原始字节，不能用 _body()（它强制 application/json 且上限 2MB）。
        # 必须在读 body 之前分流，否则 Excel 根本进不来。
        if path == "/api/import/upload":
            if self._cross_site():
                return self._send_json({"ok": False, "error": "跨站请求被拒绝"}, 403)
            user = self._require_user()
            if not user:
                return
            if not self._allowed_page(user, path):
                return self._send_json(
                    {"ok": False, "error": "当前角色无权导入数据"}, 403)
            return self._import_upload(u, user)
        try:
            body = self._body()
        except OverflowError:
            return self._send_json(
                {"ok": False, "error": "请求体过大（上限 %d MB）"
                 % (MAX_BODY_BYTES // 1024 // 1024)}, 413)
        except Exception:  # noqa: BLE001  非法长度/非法 JSON 都是 400，不能抛到 handler 外
            return self._send_json({"ok": False, "error": "请求体不合法"}, 400)
        if self._cross_site():
            return self._send_json({"ok": False, "error": "跨站请求被拒绝"}, 403)
        try:
            # ---- 公开路由：登录 / 登出 ----
            if path == "/api/login":
                uid = (body.get("user_id") or body.get("user") or "").strip()
                pwd = body.get("password") or ""
                # 反爆破：账号+来源 IP 组合计数（平台审查 S-07）。
                # 以前 key 只有 `u:<uid>`，而未登录就能从 /api/users 枚举 uid，
                # 攻击者在自己 IP 上连错 5 次就能把 boss 账号锁 300 秒（无需口令）。
                # 现在按「账号+IP」计数，再叠加来源 IP 维度：锁的是攻击者自己，
                # 换一个 IP 的合法用户不受影响。
                ip = self.client_address[0]
                keys = ("uip:%s|%s" % (uid, ip), "ip:" + ip)
                blocked, wait = LOGIN.blocked(keys)
                if blocked:
                    STORE.add_audit(None, "-", "login_blocked", {"user_id": uid},
                                    False, "限速中，剩余 %ds" % wait, 0,
                                    user={"id": uid})
                    return self._send_json(
                        {"ok": False, "error": "尝试过于频繁，请 %d 秒后再试" % wait,
                         "retry_after": wait}, 429,
                        headers=[("Retry-After", str(wait))])
                u2 = STORE.verify_login(uid, pwd)
                if not u2:
                    locked = LOGIN.fail(keys)
                    STORE.add_audit(None, "-", "login_failed", {"user_id": uid},
                                    False, "账号或口令错误", 0, user={"id": uid})
                    if locked:
                        return self._send_json(
                            {"ok": False,
                             "error": "连续失败 %d 次，账号已锁定 %d 秒"
                                      % (authmod.LOGIN_MAX_FAILS, authmod.LOGIN_LOCK_S)},
                            429)
                    return self._send_json({"ok": False, "error": "账号或口令错误"}, 401)
                LOGIN.reset(keys)
                token = STORE.create_web_session(u2["id"])
                STORE.add_audit(None, "-", "login", {"user_id": u2["id"]}, True,
                                "角色 %s" % u2.get("role"), 0, user=u2)
                return self._send_json(
                    {"ok": True, "user": u2, "perm": rbacmod.view(u2.get("role"))},
                    headers=[("Set-Cookie", authmod.cookie_header(token))])
            if path == "/api/login/demo":
                return self._demo_login(body)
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
            if path == "/api/password":
                return self._change_password(body, user)
            if not self._allowed_page(user, path):
                return self._send_json({"ok": False, "error": "当前角色无权执行该操作"}, 403)

            if path == "/api/import/preview":
                return self._import_preview(body, user)
            if path == "/api/knowledge/rebuild":
                if user.get("role") not in ("boss", "ops"):
                    return self._send_json(
                        {"ok": False, "error": "仅 boss/ops 可重建知识库"}, 403)
                return self._knowledge_rebuild(body, user)
            if path == "/api/learning/approve":
                if user.get("role") not in ("boss", "ops"):
                    return self._send_json(
                        {"ok": False, "error": "仅 boss/ops 可审批知识卡"}, 403)
                return self._learning_approve(body, user)
            if path == "/api/learning/rollback":
                if user.get("role") not in ("boss", "ops"):
                    return self._send_json(
                        {"ok": False, "error": "仅 boss/ops 可回退知识沉淀"}, 403)
                return self._learning_rollback(body, user)
            if path == "/api/learning/withdraw":
                if user.get("role") not in ("boss", "ops"):
                    return self._send_json(
                        {"ok": False, "error": "仅 boss/ops 可撤回知识卡"}, 403)
                return self._learning_withdraw(body, user)
            if path == "/api/import/commit":
                return self._import_commit(body, user)

            if path == "/api/sessions":
                sid = STORE.create_session(body.get("title") or "", user_id=user["id"])
                return self._send_json({"ok": True, "session_id": sid})
            if path == "/api/chat":
                sid = body.get("session_id")
                text = (body.get("text") or "").strip()
                # ---- 自学习拦截（在正常问答链路之前）----
                # 触发优先级：进行中的澄清卡 > 纠正句式。
                # 误判的代价被设计成无害：学习 agent 最多多问一句澄清，
                # 不确认就永不进知识库。
                open_card = STORE.learning_open_by_session(sid)
                target_msg_id = body.get("correct_msg_id")
                if open_card:
                    ostatus = open_card["status"]
                    ocid = open_card["id"]
                    if ostatus == "clarifying":
                        return self._learning_turn(sid, text, open_card, user,
                                                   target_msg_id=target_msg_id)
                    # 未结卡（needs_human/pending）也必须能「取消」，否则用户被卡住：
                    # 2026-11-21 实测：澄清失败转人工后输入「取消」被当普通聊天，
                    # 回了句"取消什么操作？"，用户彻底出不来。
                    if learnmod.is_cancel(text):
                        STORE.learning_update(ocid, status="rejected")
                        STORE.add_message(sid, "assistant",
                                          "已取消这条纠错，不会进入知识库。",
                                          {"kind": "learning", "learning_card": ocid,
                                           "learning_status": "rejected"})
                        STORE.add_audit(sid, "learning", "cancel",
                                        {"card": ocid}, True, "", 0, user=user)
                        return self._send_json({"ok": True, "cancelled": True,
                                                "learning_card": ocid,
                                                "learning_status": "rejected"})
                    if ostatus == "pending":
                        msg = ("这条纠错已经在待审批（#%d），无需重复提交。"
                               "等待 boss/ops 处理即可；输入「取消」可撤回。" % ocid)
                        STORE.add_message(sid, "assistant", msg, {
                            "kind": "learning", "learning_card": ocid,
                            "learning_status": "pending"})
                        return self._send_json({"ok": True, "reply": msg,
                                                "learning_card": ocid,
                                                "learning_status": "pending"})
                    if ostatus == "needs_human" and learnmod.looks_like_correction(text, True):
                        # 用户补了新说法：重开同一张卡，而不是再建一张（否则卡片越堆越多）
                        ev = _load_card_evidence(open_card.get("evidence"))
                        ev["correction"] = text
                        ev["history"] = []
                        ev["clarify_question"] = ""
                        STORE.learning_update(ocid, status="clarifying", rounds=0,
                                              evidence=json.dumps(ev, ensure_ascii=False))
                        STORE.add_audit(sid, "learning", "reopen",
                                        {"card": ocid}, True, "", 0, user=user)
                        return self._learning_turn(sid, text, STORE.learning_get(ocid),
                                                   user, target_msg_id=target_msg_id)
                if learnmod.looks_like_correction(text, self._prev_has_sql(sid)):
                    return self._learning_turn(sid, text, None, user,
                                               target_msg_id=target_msg_id)
                # 注意：body 里的 user_id 一律忽略，身份只来自会话
                if not text:
                    return self._send_json({"ok": False, "error": "消息为空"}, 400)
                if len(text) > MAX_TEXT_CHARS:
                    return self._send_json(
                        {"ok": False,
                         "error": "消息过长（%d 字，上限 %d 字）"
                                  % (len(text), MAX_TEXT_CHARS)}, 400)
                if sid:
                    # 2026-11-21 QA 实测：不存在的 session_id 会被静默接受，
                    # 消息写进 messages 表但 sessions 里没有对应行（孤儿数据）。
                    # 必须显式 404，让调用方先建会话。
                    if STORE.get_session(sid) is None:
                        return self._send_json(
                            {"ok": False, "error": "会话不存在，请先新建会话",
                             "session_not_found": True}, 404)
                    if not self._can_access_session(sid, user):
                        return self._send_json({"ok": False, "error": "无权访问该会话"}, 403)
                else:
                    sid = STORE.create_session(
                        storemod.session_title_from_text(text), user_id=user["id"])
                t_req = time.time()
                trace_id = "tr_" + uuid.uuid4().hex[:12]
                history_hash = transcript.history_hash(
                    STORE.list_messages(sid, limit=20))
                try:
                    out = handle_chat(sid, text, user=user,
                                      picked_db=(body.get("db") or "").strip() or None)
                except Exception as e:  # noqa: BLE001  记录失败轮次后再交给 500
                    transcript.record_turn(
                        STORE, sid, user, text,
                        {"ok": False, "answer": "内部错误", "error": str(e)},
                        trace_id=trace_id, history_hash_value=history_hash,
                        elapsed_ms=int((time.time() - t_req) * 1000))
                    raise
                if not isinstance(out, dict):
                    out = {"ok": False, "answer": "空响应", "error": "empty result"}
                elapsed_ms = int((time.time() - t_req) * 1000)
                out["trace_id"] = trace_id
                transcript.record_turn(
                    STORE, sid, user, text, out, trace_id=trace_id,
                    history_hash_value=history_hash, elapsed_ms=elapsed_ms)
                out["session_id"] = sid
                return self._send_json(out)
            if path == "/api/kb/promote":
                # 手动沉淀：从某个高频问题找到它的 SQL，写进知识库并置 verified
                # 2026-11-21 平台审查 S-01：这是写共享知识库的管理操作，
                # 必须显式授权 + 过人工确认语义（analyst/cs 没有写权限，
                # 以前却能 verified=1 投毒，还能删别人的沉淀）。
                if not rbacmod.can_manage_kb(user.get("role")):
                    return self._send_json(
                        {"ok": False,
                         "error": "你的角色没有知识库写权限（需要 boss/ops）"}, 403)
                q = body.get("question") or ""
                db = body.get("db") or ""
                sql_text = body.get("sql") or ""
                if not sql_text:
                    sql_text = _find_sql_for_question(q, db or None)
                if not sql_text:
                    return self._send_json(
                        {"ok": False, "error": "找不到对应的 SQL，请先执行一次，"
                                               "或把当前 SQL 一起传上来（body.sql）"}, 400)
                db = db or DEFAULT_DB
                if not rbacmod.can_use_db(user.get("role"), db):
                    return self._send_json(
                        {"ok": False, "error": "你的角色无权在该库沉淀查询"}, 403)
                # 入库前必须过 guard：否则知识库可以被投毒，
                # 而且 verified=1 的模式会展示给所有人（审计 P1 #9）。
                try:
                    from plugins.nl2s import api as nlapi
                    sql_text, gerr = nlapi.guard(sql_text, 100, db=db,
                                                 extra_dbs=nlapi.extra_dbs())
                except Exception as e:  # noqa: BLE001
                    return self._send_json(
                        {"ok": False, "error": "SQL 校验失败：%s" % e}, 400)
                if gerr:
                    return self._send_json(
                        {"ok": False, "error": "SQL 未通过安全校验：%s" % gerr}, 400)
                pid = CACHE.harvest(q, db, sql_text, verified=True,
                                    creator=user.get("id") or "",
                                    data_version=qcache.data_version(opaths.CATALOG_DIR, db),
                                    scope=qcache.authz_scope_hash(user.get("role")) or "")
                return self._send_json({"ok": True, "pattern_id": pid,
                                        "sql": sql_text})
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
            return self._internal_error("POST " + path, e)

    # ---------------- DELETE ----------------
    def do_DELETE(self):
        u = urlparse(self.path)
        if self._cross_site():
            return self._send_json({"ok": False, "error": "跨站请求被拒绝"}, 403)
        user = self._require_user()
        if not user:
            return
        try:
            if not self._allowed_page(user, u.path):
                return self._send_json({"ok": False, "error": "当前角色无权执行该操作"}, 403)
            if u.path.startswith("/api/kb/patterns/"):
                pid = u.path.rsplit("/", 1)[-1]
                # 2026-11-21 平台审查 S-01：只有 boss/ops 能删沉淀；
                # 非 boss 只能删本角色 scope 的沉淀，避免跨角色删别人的资产。
                if not rbacmod.can_manage_kb(user.get("role")):
                    return self._send_json(
                        {"ok": False, "error": "你的角色没有知识库管理权限"}, 403)
                pat = STORE.get_pattern(pid)
                if not pat:
                    return self._send_json({"ok": False, "error": "沉淀不存在"}, 404)
                if user.get("role") != "boss" \
                        and (pat.get("scope") or "") != user.get("role"):
                    return self._send_json(
                        {"ok": False, "error": "不能删除其他角色的沉淀"}, 403)
                STORE.delete_pattern(pid)
                return self._send_json({"ok": True})
            if u.path.startswith("/api/saved/"):
                qid = u.path.rsplit("/", 1)[-1]
                STORE.delete_saved_query(qid)
                return self._send_json({"ok": True})
            if u.path.startswith("/api/sessions/"):
                sid = u.path.rsplit("/", 1)[-1]
                # QA D7：删不存在的会话以前静默返回 ok=true，调用方以为删掉了
                if STORE.get_session(sid) is None:
                    return self._send_json(
                        {"ok": False, "error": "会话不存在"}, 404)
                if not self._can_access_session(sid, user):
                    return self._send_json({"ok": False, "error": "无权删除该会话"}, 403)
                STORE.delete_session(sid)
                try:
                    transcript.delete_session_files(sid)
                except Exception:  # noqa: BLE001
                    pass
                return self._send_json({"ok": True})
            return self._send_json({"ok": False, "error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            return self._internal_error("DELETE " + u.path, e)


def _load_index():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "<!doctype html><meta charset=utf-8><h1>index.html 缺失</h1>"


INDEX_HTML = ""  # 启动时加载，改 html 不用重启逻辑


class BoundedHTTPServer(ThreadingHTTPServer):
    """固定并发上限的 HTTP 服务。

    ThreadingHTTPServer 默认"一个连接一个线程、不限数量"：
    一个卡住的云端 LLM 调用就能把线程堆满（审计 P0 #3）。
    这里用信号量卡住并发，满了直接 503，不排队、不起线程——
    "快速失败"比"排队等 120 秒再超时"对用户更有用。
    """

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, max_workers=MAX_WORKERS):
        self._slots = threading.BoundedSemaphore(max_workers)
        self.max_workers = max_workers
        ThreadingHTTPServer.__init__(self, addr, handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                body = b'{"ok":false,"error":"busy","retry_after":2}'
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Retry-After: 2\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n" + body)
            except Exception:  # noqa: BLE001
                pass
            self.shutdown_request(request)
            return
        try:
            ThreadingHTTPServer.process_request(self, request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            ThreadingHTTPServer.process_request_thread(self, request, client_address)
        finally:
            self._slots.release()


def main(argv=None):
    # Windows 控制台默认 cp1252/cp936，启动 banner 里的中文会直接
    # UnicodeEncodeError 崩掉整个服务（实测踩过）。强制切成 UTF-8。
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  老版本 Python / 非文本流
            pass

    argv = list(sys.argv[1:] if argv is None else argv)
    if "--reset-passwords" in argv:
        try:
            n = STORE.reset_passwords()
            print("已重置 %d 个账号的口令为 PLATFORM_DEFAULT_PASSWORD" % n)
        except Exception as e:  # noqa: BLE001
            print("重置失败：%s" % e)
            return 1
        return 0

    try:
        transcript.prune_archives()
    except Exception:  # noqa: BLE001  冷存档清理失败不阻断启动
        pass
    try:
        n_stale = CACHE.audit_ineligible()
        if n_stale:
            print("  缓存审计: 失效 %d 条语义可疑模式（详见 stderr）" % n_stale)
    except Exception:  # noqa: BLE001
        pass
    port = int(os.environ.get("PLATFORM_PORT") or 8800)
    srv = BoundedHTTPServer(("127.0.0.1", port), Handler)
    print("=" * 60)
    print("agent 调度平台")
    print("=" * 60)
    print("  地址: http://127.0.0.1:%d" % port)
    print("  插件: %s" % ", ".join(sorted(oreg.load(opaths.PLUGINS_ROOT)[0])))
    print("  写操作需人工确认: %s" % ", ".join(sorted(gatemod.WRITE_PLUGINS)))
    print("  分发模式: %s（PLATFORM_INPROC=%s）"
          % ("进程内" if INPROC else "子进程隔离", "1" if INPROC else "0"))
    print("  并发上限: %d 线程 / 请求 %ds 超时 / body ≤ %dMB"
          % (MAX_WORKERS, REQUEST_TIMEOUT_S, MAX_BODY_BYTES // 1024 // 1024))
    print("  数据: %s" % os.path.join(DATA_DIR, "platform.db"))
    st = STORE.harvest_stats(1)
    print("  采集健康: 成功率 %.1f%%（近 24h 失败 %d 次）"
          % (st["success_rate"], st["fail"]))
    if st["fail"] > 0:
        print("  ⚠ 有采集失败，去 /api/kb/harvest 或「采集监控」页排查")
    print("  改口令: 在 .env 配 PLATFORM_DEFAULT_PASSWORD，再执行 "
          "`python -m platform_app.server --reset-passwords`")
    try:
        if authmod.default_password() and not STORE.configured_password_matches():
            print("  ⚠ 配置口令与数据库不一致：当前 4 个账号都会登录失败。\n"
                  "    执行 `python -m platform_app.server --reset-passwords` 同步。")
    except Exception:  # noqa: BLE001  启动检查不能阻断服务
        pass
    print("  按 Ctrl+C 停止")
    print()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        try:
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
        STORE.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())