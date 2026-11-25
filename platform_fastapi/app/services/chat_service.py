# -*- coding: utf-8 -*-
"""对话服务层：把 do_POST 里那 90 行"前置校验 + 落盘"搬出来。

迁移最容易犯的错：把 handler 里的 if/else 原样抄进新路由。
抄完之后你得到的是"FastAPI 版的 http.server"，分层只是换了个门牌。

这里做的是另一件事：
    路由只负责  HTTP 语义（状态码、Cookie、Content-Type）
    服务负责    业务语义（会话归属、超长、trace 落盘、阶段编排）

对应关系（server.py:2700-2790）：
    401/403/404/400 的判定   -> prepare_turn()
    handle_chat + 落盘       -> run_turn()
    返回体补 trace_id/sid    -> finish_turn()
    自学习/纠错拦截          -> try_learning()
"""
from __future__ import annotations

import inspect
import json
import logging
import threading
import time
import uuid
from typing import Any, Iterator

from app.core.config import SETTINGS
from app.core.errors import AppError, NotFound
from app.core.security import assert_session_access
from app.core.sse import SSEEvent
from app.services import legacy_bridge

log = logging.getLogger("platform.chat")

# 演示用的阶段计划：和真实链路一一对应，前端可以照这个顺序渲染
STAGE_PLAN: list[tuple[str, str]] = [
    ("route", "判断意图：读 / 写 / 知识"),
    ("metric", "命中指标语义层（0 次 LLM）"),
    ("select_table", "BM25 选表"),
    ("gen_sql", "生成 SQL"),
    ("guard", "SQL 安全校验"),
    ("execute", "执行查询"),
    ("summarize", "组织回答"),
]


def _store():
    from app.api import deps
    return deps.store()


def _text(body: Any) -> str:
    """请求文本（Pydantic 已 strip；这里再兜一次，防止直接调服务层）。"""
    return (body.text or "").strip()


def _picked_db(body: Any) -> str | None:
    return (getattr(body, "db", None) or "").strip() or None


def prepare_turn(body: Any, user: dict) -> tuple[str, str, str]:
    """前置校验 + 取/建会话。返回 (sid, trace_id, history_hash)。"""
    from platform_app import transcript
    from platform_app.store import session_title_from_text

    text = _text(body)
    if not text:
        raise AppError("消息为空")
    if len(text) > SETTINGS.max_text_chars:
        raise AppError(f"消息过长（{len(text)} 字，上限 {SETTINGS.max_text_chars} 字）")

    sid = getattr(body, "session_id", None)
    if sid:
        # 不存在的 session_id 必须 404：静默接受会写进孤儿消息（QA 实测过）
        if _store().get_session(sid) is None:
            raise NotFound("会话不存在，请先新建会话", session_not_found=True)
        assert_session_access(sid, user)
    else:
        sid = _store().create_session(session_title_from_text(text),
                                      user_id=user["id"])

    trace_id = "tr_" + uuid.uuid4().hex[:12]
    hist = transcript.history_hash(_store().list_messages(sid, limit=20))
    return sid, trace_id, hist


def finish_turn(sid: str, user: dict, text: str, out: dict, *,
                trace_id: str, hist_hash: str, t0: float) -> dict:
    """补 trace_id / session_id 并把这一轮落盘（成功失败都留痕）。"""
    from platform_app import transcript

    if not isinstance(out, dict):
        out = {"ok": False, "answer": "空响应", "error": "empty result"}
    elapsed_ms = int((time.time() - t0) * 1000)
    out["trace_id"] = trace_id
    out["session_id"] = sid
    transcript.record_turn(_store(), sid, user, text, out, trace_id=trace_id,
                           history_hash_value=hist_hash, elapsed_ms=elapsed_ms)
    return out


# ---------------- 自学习 / 纠错 ----------------
def _prev_has_sql(sid: str) -> bool:
    for m in _store().recent_messages(sid, limit=6, role="assistant"):
        if (m.get("meta") or {}).get("sql"):
            return True
    return False


def try_learning(sid: str, text: str, user: dict,
                 correct_msg_id: int | None = None) -> tuple[dict | None, int]:
    """复刻旧 do_POST /api/chat 的自学习拦截顺序。

    必须排在 handle_chat 之前：旧服务在这里先判断"进行中的澄清卡/取消/
    新纠错"，命中就不进正常问答。迁移时整段丢了，用户点纠错会退化成
    普通提问——这是功能回归，不是小问题。

    返回 `(payload, status)`；`(None, 200)` 表示"不是学习回合"。
    status 必须保留：旧 `_learning_turn` 的"没有可纠正的数据回答"是 400，
    新服务不能把它吞成 200。
    """
    from platform_app import learning as learnmod
    from platform_app.server import _load_card_evidence

    store = _store()
    card = store.learning_open_by_session(sid)
    if card:
        cid = card["id"]
        status = card["status"]
        if status == "clarifying":
            payload, code, _headers = legacy_bridge.call(
                "_learning_turn", sid, text, card, user,
                target_msg_id=correct_msg_id)
            return payload, code
        # 未结卡（needs_human/pending）也必须能「取消」，否则用户被卡住。
        if learnmod.is_cancel(text):
            store.learning_update(cid, status="rejected")
            store.add_message(
                sid, "assistant", "已取消这条纠错，不会进入知识库。",
                {"kind": "learning", "learning_card": cid,
                 "learning_status": "rejected"})
            store.add_audit(sid, "learning", "cancel", {"card": cid},
                            True, "", 0, user=user)
            return ({"ok": True, "cancelled": True, "learning_card": cid,
                     "learning_status": "rejected"}, 200)
        if status == "pending":
            msg = ("这条纠错已经在待审批（#%d），无需重复提交。"
                   "等待 boss/ops 处理即可；输入「取消」可撤回。" % cid)
            store.add_message(sid, "assistant", msg, {
                "kind": "learning", "learning_card": cid,
                "learning_status": "pending"})
            return ({"ok": True, "reply": msg, "learning_card": cid,
                     "learning_status": "pending"}, 200)
        if status == "needs_human" and learnmod.looks_like_correction(text, True):
            # 用户补了新说法：重开同一张卡，而不是再建一张
            ev = _load_card_evidence(card.get("evidence"))
            ev["correction"] = text
            ev["history"] = []
            ev["clarify_question"] = ""
            store.learning_update(
                cid, status="clarifying", rounds=0,
                evidence=json.dumps(ev, ensure_ascii=False))
            store.add_audit(sid, "learning", "reopen", {"card": cid},
                            True, "", 0, user=user)
            payload, code, _headers = legacy_bridge.call(
                "_learning_turn", sid, text, store.learning_get(cid), user,
                target_msg_id=correct_msg_id)
            return payload, code

    if learnmod.looks_like_correction(text, _prev_has_sql(sid)):
        payload, code, _headers = legacy_bridge.call(
            "_learning_turn", sid, text, None, user,
            target_msg_id=correct_msg_id)
        return payload, code
    return None, 200


# ---------------- 非流式 ----------------
# 演示回答带 markdown 表格：前端 enhanceTables 会把它渲染成可点条形图
# （点条目直接下钻），demo 联调时前端"结果即下钻"交互才能真实走通。
_DEMO_ANSWER = (
    "演示模式（连真实库后即为真实数据）：\n\n"
    "| 城市 | 订单数 |\n"
    "|---|---|\n"
    "| 厦门 | 4 |\n"
    "| 深圳 | 3 |\n"
    "| 郑州 | 2 |\n"
    "| 泉州 | 1 |\n\n"
    "口径：已支付 = paid + completed + shipped + refunded，不含已取消。\n\n"
    "点条形图里的城市可以直接下钻看明细 ↓"
)


def _demo_payload() -> dict:
    return {
        "ok": True,
        "answer": _DEMO_ANSWER,
        "sql": "SELECT city, COUNT(*) AS n FROM 04_fact_order GROUP BY city ORDER BY n DESC",
        "rows": [{"city": "厦门", "n": 4}, {"city": "深圳", "n": 3}],
        "path": "demo",
    }


def _demo_persist(sid: str, text: str, out: dict) -> None:
    """demo 也要落消息：否则前端刷新后会话是空的，没法联调历史。"""
    store = _store()
    store.add_message(sid, "user", text)
    store.add_message(sid, "assistant", out.get("answer") or "",
                      {"path": "demo", "sql": out.get("sql")})


def run_turn(body: Any, user: dict) -> dict:
    """非流式：/api/chat 原样保留，迁移期双跑对照用。"""
    sid, trace_id, hist = prepare_turn(body, user)
    t0 = time.time()
    text = _text(body)

    if SETTINGS.chat_backend == "demo":
        # 演示链路不碰库也不调模型：只为了让前端在 migrations 期间有东西可联调
        out = _demo_payload()
        _demo_persist(sid, text, out)
        return finish_turn(sid, user, text, out, trace_id=trace_id,
                           hist_hash=hist, t0=t0)

    learned, learn_status = try_learning(
        sid, text, user, getattr(body, "correct_msg_id", None))
    if learned is not None:
        if learn_status >= 400:
            # 保留旧状态码：例如"没有可纠正的数据回答"是 400，不是 200
            extra = {k: v for k, v in learned.items()
                     if k not in ("ok", "error", "code")}
            raise AppError(str(learned.get("error") or "纠错失败"),
                           status=learn_status, code=learned.get("code"),
                           **extra)
        learned.setdefault("session_id", sid)
        learned.setdefault("trace_id", trace_id)
        return learned

    from platform_app import server as legacy
    try:
        out = legacy.handle_chat(sid, text, user=user,
                                 picked_db=_picked_db(body))
    except Exception as exc:  # noqa: BLE001
        # 旧实现在 except 里先 record_turn 再 raise；迁移后不能丢失败轮次，
        # 否则看板"失败分类"和复盘会少数据。
        log.exception("chat failed sid=%s", sid)
        try:
            finish_turn(sid, user, text,
                        {"ok": False, "answer": "内部错误", "error": str(exc)},
                        trace_id=trace_id, hist_hash=hist, t0=t0)
        except Exception:  # noqa: BLE001
            log.exception("record failed turn failed sid=%s", sid)
        raise
    return finish_turn(sid, user, text, out, trace_id=trace_id,
                       hist_hash=hist, t0=t0)


# ---------------- 流式 ----------------
def _stage(name: str, label: str, ms: int = 0, status: str = "ok") -> SSEEvent:
    return SSEEvent("stage", {"stage": name, "label": label,
                              "ms": ms, "status": status})


def _demo_turn(body: Any, user: dict,
               prepared: tuple[str, str, str]) -> Iterator[SSEEvent]:
    """不连库不调 LLM：按固定节奏把阶段和文本吐出来，前端可以立刻联调。"""
    sid, trace_id, hist = prepared
    text = _text(body)
    wall0 = time.time()
    t0 = time.monotonic()
    yield SSEEvent("hello", {"session_id": sid, "trace_id": trace_id})

    last = t0
    for name, label in STAGE_PLAN:
        time.sleep(0.15 if name != "execute" else 0.35)
        now = time.monotonic()
        yield _stage(name, label, ms=int((now - last) * 1000))
        last = now
        if name == "gen_sql":
            for chunk in ("SELECT city, COUNT(*) AS n ",
                          "FROM 04_fact_order ",
                          "WHERE order_status IN ('paid','completed') ",
                          "GROUP BY city ORDER BY n DESC;"):
                time.sleep(0.05)
                yield SSEEvent("delta", {"kind": "sql", "text": chunk})

    answer = _DEMO_ANSWER
    for i in range(0, len(answer), 12):
        yield SSEEvent("delta", {"kind": "answer", "text": answer[i:i + 12]})
        time.sleep(0.03)

    out = _demo_payload()
    _demo_persist(sid, text, out)
    out = finish_turn(sid, user, text, out, trace_id=trace_id,
                      hist_hash=hist, t0=wall0)
    yield SSEEvent("done", {
        "ok": True, "session_id": sid, "trace_id": trace_id,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "answer": out.get("answer"), "sql": out.get("sql"),
        "buffered": False,
    })


def _legacy_turn(body: Any, user: dict,
                 prepared: tuple[str, str, str]) -> Iterator[SSEEvent]:
    """真实链路：把 handle_chat 放进工作线程，边跑边把 stage 推出来。

    需要一个"回调 -> 生成器"的桥：handle_chat 是阻塞函数，没法 yield。
    做法是给它一个 on_stage 回调，回调把事件塞进队列，本生成器从队列取。
    MIGRATION.md §3 给了 handle_chat 加 on_stage 的 6 行改动。
    """
    from platform_app import server as legacy

    sid, trace_id, hist = prepared
    text = _text(body)
    wall0 = time.time()
    t0 = time.monotonic()
    yield SSEEvent("hello", {"session_id": sid, "trace_id": trace_id})

    # 自学习优先：命中时直接返回学习结果，不再进 handle_chat。
    # 放在 hello 之后，保证客户端先拿到连接确认，不被 LLM 澄清卡住首字节。
    learned, learn_status = try_learning(
        sid, text, user, getattr(body, "correct_msg_id", None))
    if learned is not None:
        if learn_status >= 400:
            yield SSEEvent("error", {
                "ok": False,
                "error": str(learned.get("error") or "纠错失败"),
                "code": learned.get("code") or "LEARNING_FAILED",
                **{k: v for k, v in learned.items()
                   if k not in ("ok", "error", "code")},
            })
            return
        learned.setdefault("session_id", sid)
        learned.setdefault("trace_id", trace_id)
        yield SSEEvent("result", learned)
        yield SSEEvent("done", {
            "ok": True, "session_id": sid, "trace_id": trace_id,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
            "buffered": True,
        })
        return

    chan: "list[Any]" = []
    lock = threading.Lock()
    cv = threading.Condition(lock)
    box: dict[str, Any] = {}

    takes_hook = "on_stage" in inspect.signature(legacy.handle_chat).parameters

    def on_stage(name: str, info: dict | None = None) -> None:
        with cv:
            chan.append(_stage(name, (info or {}).get("label", name),
                               (info or {}).get("ms", 0)))
            cv.notify()

    def run() -> None:
        try:
            kw = {"user": user, "picked_db": _picked_db(body)}
            if takes_hook:
                kw["on_stage"] = on_stage
            box["out"] = legacy.handle_chat(sid, text, **kw)
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            with cv:
                box["done"] = True
                cv.notify()

    threading.Thread(target=run, daemon=True, name="chat-turn").start()

    yield _stage("route", "开始处理", 0, "running")
    while True:
        with cv:
            while not chan and not box.get("done"):
                cv.wait(0.2)
            pending, chan[:] = list(chan), []
            finished = bool(box.get("done"))
        for ev in pending:
            yield ev
        if finished and not pending:
            break

    if "error" in box:
        exc = box["error"]
        # 失败轮次也要留痕（旧 server.py:2760 的行为）
        try:
            finish_turn(sid, user, text,
                        {"ok": False, "answer": "内部错误", "error": str(exc)},
                        trace_id=trace_id, hist_hash=hist, t0=wall0)
        except Exception:  # noqa: BLE001
            log.exception("record failed stream turn failed sid=%s", sid)
        yield SSEEvent("error", {"ok": False, "error": str(exc),
                                 "code": "CHAT_FAILED"})
        return

    out = finish_turn(sid, user, text, box.get("out") or {},
                      trace_id=trace_id, hist_hash=hist, t0=wall0)
    # 已有完整答案：告诉前端可以丢掉增量文本，用 result 覆盖（防两边不一致）
    yield SSEEvent("result", out)
    yield SSEEvent("done", {"ok": True, "session_id": sid, "trace_id": trace_id,
                            "elapsed_ms": int((time.monotonic() - t0) * 1000),
                            "buffered": True})


def stream_turn(body: Any, user: dict,
                prepared: tuple[str, str, str]) -> Iterator[SSEEvent]:
    """入口：按配置选演示链路或真实链路。

    prepared 由路由层先算好：校验失败要能在**开流之前**返回 400/403，
    否则浏览器只能收到一个 200 + 流内 error，前端得为两种失败写两套处理。
    """
    if SETTINGS.chat_backend == "demo":
        return _demo_turn(body, user, prepared)
    return _legacy_turn(body, user, prepared)
