# -*- coding: utf-8 -*-
"""会话记录：热库 turn_trace + 冷存档 JSONL + Markdown/JSONL 导出。

设计：只存“一问一答”不够——失败轮次（如订单表没有 o.quantity）必须能还原
决策、SQL、错误码、纠错次数、模型版本。故每轮保存一条轨迹：

  热库  platform_app/store.py: turn_trace（可查询、可审计）
  冷存  data/transcripts/YYYY/MM/DD/<session_id>.jsonl（append-only、可回放）
  导出  Markdown（人看）/ JSONL（机器/分析）

隐私：入库/落盘前按手机号/身份证/邮箱/银行卡做掩码；原文不落。
"""
import glob
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIR = os.path.join(ROOT, "data", "transcripts")
SCHEMA_VERSION = 1

_lock = threading.Lock()

_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_IDCARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BANK = re.compile(r"(?<!\d)\d{16,19}(?!\d)")


def mask_text(value):
    """对自由文本做 PII 掩码；只处理明确像 PII 的模式，不碰普通数字。"""
    if not isinstance(value, str) or not value:
        return value
    s = _PHONE.sub(lambda m: m.group(0)[:3] + "****" + m.group(0)[-2:], value)
    s = _IDCARD.sub(lambda m: m.group(0)[:4] + "**********" + m.group(0)[-2:], s)
    s = _EMAIL.sub(lambda m: (m.group(0)[0] + "***" + m.group(0)[m.group(0).find("@"):]), s)
    s = _BANK.sub(lambda m: "****" + m.group(0)[-4:], s)
    return s


def mask_obj(obj):
    """递归掩码 dict/list/str（只用于会话记录，不改业务内存对象）。"""
    if isinstance(obj, dict):
        return {k: mask_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_obj(v) for v in obj]
    if isinstance(obj, str):
        return mask_text(obj)
    return obj


def _root():
    return (os.environ.get("PLATFORM_TRANSCRIPT_DIR") or DEFAULT_DIR).strip()


def _safe_sid(sid):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(sid or "unknown"))[:120]


def _iso(ts=None):
    return datetime.fromtimestamp(ts or time.time()).astimezone().isoformat(timespec="seconds")


def history_hash(messages):
    """对实际使用的历史做稳定指纹，便于复现“多轮路由被带偏”。"""
    try:
        slim = [{"role": m.get("role"), "content": (m.get("content") or "")[:500]}
                for m in (messages or [])[-8:]]
        return hashlib.sha256(json.dumps(slim, ensure_ascii=False,
                                         sort_keys=True).encode("utf-8")).hexdigest()[:16]
    except Exception:  # noqa: BLE001
        return ""


def _model():
    try:
        from orchestrator import llm
        return str((llm.config() or {}).get("model") or "")
    except Exception:  # noqa: BLE001
        return os.environ.get("LLM_MODEL") or ""


def _int_of(v):
    """宽松转 int：厂商可能给字符串、给 None、给浮点。转不了就 0。

    记账字段绝不能因为类型不合把整条轨迹写失败——宁可少记一个数。
    """
    try:
        return max(0, int(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def _status(out):
    env = (out or {}).get("envelope") or {}
    if out.get("needs_confirm"):
        return "needs_confirm"
    if out.get("denied") or out.get("reason") == "no_write_permission":
        return "denied"
    if out.get("ok") is False or env.get("ok") is False:
        return "error"
    return "ok"


def build_trace(session_id, user, question, out, trace_id=None,
                history_hash_value="", elapsed_ms=0):
    """从 handle_chat 的返回值构造一条可落库/可导出的轨迹（已脱敏）。"""
    out = out if isinstance(out, dict) else {"ok": False, "answer": str(out or "")}
    env = out.get("envelope") or {}
    data = env.get("data") or {}
    err = env.get("error") or {}
    decision = out.get("decision") or {}
    params = decision.get("params") or {}
    tid = trace_id or ("tr_" + uuid.uuid4().hex[:12])
    sql = out.get("sql") or data.get("sql") or ""
    row_count = out.get("row_count")
    if row_count is None:
        row_count = data.get("row_count")
    if row_count is None:
        rows = out.get("rows")
        row_count = len(rows) if isinstance(rows, list) else 0
    error_code = (err.get("code") or "")
    if not error_code and out.get("reason"):
        error_code = str(out.get("reason"))
    error_detail = err.get("message") or out.get("error") or ""
    if not isinstance(error_detail, str):
        error_detail = json.dumps(error_detail, ensure_ascii=False, default=str)
    answer = out.get("answer") or ""
    meta = env.get("meta") or {}
    # token 由 orchestrator 逐跳累加后放在 out["usage"]（见 main._merge_usage）。
    # 缺失（如全部走规则/缓存，一次模型都没调）时记 0，不留 NULL：
    # 统计时 SUM 遇到 NULL 会把整列变 NULL，反而看不出"这轮真的零成本"。
    usage = out.get("usage") or {}
    trace = {
        "turn_id": tid,
        "trace_id": tid,
        "session_id": session_id,
        "user_id": (user or {}).get("id") or "",
        "role": (user or {}).get("role") or "",
        "status": _status(out),
        "plugin": out.get("plugin") or decision.get("plugin") or "",
        "action": decision.get("action") or "",
        "question": mask_text(question or ""),
        "llm_text": mask_text(out.get("llm_text") or ""),
        "decision": json.dumps(mask_obj(decision), ensure_ascii=False, default=str),
        "params": json.dumps(mask_obj(params), ensure_ascii=False, default=str),
        "sql_text": mask_text(sql)[:4000],
        "sql_source": out.get("sql_source") or data.get("path") or "",
        "row_count": int(row_count or 0),
        "error_code": str(error_code)[:120],
        "error_detail": mask_text(str(error_detail))[:1000],
        "repair_attempts": int(data.get("repairs") or 0),
        "llm_hops": int(out.get("llm_hops") or meta.get("llm_hops") or 0),
        "model": _model(),
        "prompt_chars": int(data.get("prompt_chars") or meta.get("prompt_chars") or 0),
        "prompt_tokens": _int_of(usage.get("prompt_tokens")),
        "completion_tokens": _int_of(usage.get("completion_tokens")),
        "total_tokens": _int_of(usage.get("total_tokens")),
        "elapsed_ms": int(elapsed_ms or out.get("elapsed_ms") or 0),
        "history_hash": history_hash_value or "",
        "answer": mask_text(answer),
        "created_at": time.time(),
    }
    return trace


def _day_dir(ts):
    d = datetime.fromtimestamp(ts or time.time())
    return os.path.join(_root(), d.strftime("%Y"), d.strftime("%m"), d.strftime("%d"))


def _append_jsonl(trace):
    """追加一行；失败只写 stderr，绝不影响对话主链路。"""
    try:
        path = os.path.join(_day_dir(trace.get("created_at")), _safe_sid(trace.get("session_id")) + ".jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        line = dict(trace)
        line["schema"] = SCHEMA_VERSION
        line["event"] = "turn"
        line["ts"] = _iso(trace.get("created_at"))
        raw = json.dumps(line, ensure_ascii=False, default=str)
        with _lock:
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(raw + "\n")
                f.flush()
        return path
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[transcript] jsonl write failed: %s\n" % e)
        return ""


def record_turn(store, session_id, user, question, out, trace_id=None,
                history_hash_value="", elapsed_ms=0):
    """记录一轮：写 turn_trace + JSONL。返回轨迹 dict（失败返回 None）。"""
    try:
        trace = build_trace(session_id, user, question, out, trace_id=trace_id,
                            history_hash_value=history_hash_value,
                            elapsed_ms=elapsed_ms)
        saved = store.add_turn_trace(trace)
        if saved:
            trace.update(saved)
        trace["jsonl_path"] = _append_jsonl(trace)
        return trace
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[transcript] record failed: %s\n" % e)
        return None


def _loads(v, default):
    try:
        return json.loads(v) if isinstance(v, str) and v else default
    except Exception:  # noqa: BLE001
        return default


def export_markdown(store, session_id):
    session = store.get_session(session_id) or {"id": session_id, "title": "会话"}
    traces = store.list_turn_traces(session_id)
    lines = ["# 会话记录：%s" % (session.get("title") or "未命名"), "",
             "- 会话 ID：`%s`" % session_id,
             "- 用户：%s（%s）" % (session.get("user_id") or "-", session.get("role") or "-"),
             "- 创建时间：%s" % _iso(session.get("created_at")),
             "- 导出时间：%s" % _iso(), ""]
    if not traces:
        # 导出要全量：limit=None 才不会被"最近 200 条"截断
        for m in store.list_messages(session_id, limit=None):
            lines += ["## %s · %s" % (m.get("role"), _iso(m.get("created_at"))), "",
                      m.get("content") or "", ""]
        return "\n".join(lines), "session_%s.md" % _safe_sid(session_id)

    for t in traces:
        ts = _iso(t.get("created_at"))
        status = t.get("status") or "ok"
        title = "## 第 %s 轮 · %s · %s" % (t.get("turn_seq"), ts, status)
        lines += [title, "", "**用户**：%s" % (t.get("question") or ""), "",
                  "**助手**：%s" % (t.get("answer") or ""), ""]
        lines += ["<details><summary>运行轨迹（%s / %s / %s 跳 / %sms）</summary>"
                  % (t.get("plugin") or "-", t.get("model") or "-",
                     t.get("llm_hops") or 0, t.get("elapsed_ms") or 0), ""]
        if t.get("sql_text"):
            lines += ["**SQL**（%s）：" % (t.get("sql_source") or "-"), "```sql",
                      t.get("sql_text"), "```", ""]
        if t.get("error_code") or t.get("error_detail"):
            lines += ["**错误**：`%s` %s" % (t.get("error_code") or "-",
                                            t.get("error_detail") or ""), ""]
        lines += ["- 参数：`%s`" % (t.get("params") or "{}"),
                  "- 决策：`%s`" % (t.get("decision") or "{}"),
                  "- 行数：%s；纠错次数：%s；prompt 字符：%s；历史指纹：%s"
                  % (t.get("row_count") or 0, t.get("repair_attempts") or 0,
                     t.get("prompt_chars") or 0, t.get("history_hash") or "-"),
                  "", "</details>", ""]
    return "\n".join(lines), "session_%s.md" % _safe_sid(session_id)


def export_jsonl(store, session_id):
    traces = store.list_turn_traces(session_id)
    if traces:
        rows = []
        for t in traces:
            row = dict(t)
            row["schema"] = SCHEMA_VERSION
            row["event"] = "turn"
            row["ts"] = _iso(t.get("created_at"))
            rows.append(json.dumps(row, ensure_ascii=False, default=str))
    else:
        rows = [json.dumps({"event": "message", **m}, ensure_ascii=False, default=str)
                for m in store.list_messages(session_id, limit=None)]
    return "\n".join(rows) + ("\n" if rows else ""), "session_%s.jsonl" % _safe_sid(session_id)


def delete_session_files(session_id):
    """删除某会话的 JSONL 冷存档（隐私删除时调用）。"""
    pattern = os.path.join(_root(), "**", _safe_sid(session_id) + ".jsonl")
    n = 0
    for p in glob.glob(pattern, recursive=True):
        try:
            os.remove(p)
            n += 1
        except OSError:
            pass
    return n


def prune_archives(keep_days=365):
    """清理超过保留期的 JSONL 冷存档；返回删除文件数。"""
    try:
        keep = int(os.environ.get("PLATFORM_TRANSCRIPT_FILE_DAYS") or keep_days)
    except (TypeError, ValueError):
        keep = keep_days
    if keep <= 0:
        return 0
    cutoff = time.time() - keep * 86400
    n = 0
    for p in glob.glob(os.path.join(_root(), "**", "*.jsonl"), recursive=True):
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
                n += 1
        except OSError:
            pass
    return n
