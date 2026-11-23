# -*- coding: utf-8 -*-
"""对话路由：问答（普通 + 流式）、会话 CRUD、待确认、导出。

对应 server.py:
    /api/chat           2700-2790
    /api/sessions       2570 / 2695 / 2856
    /api/pending        2544
    /api/confirm|/cancel 2800-2810 → do_confirm 1234 / do_cancel 1339
    /api/sessions/{sid}/export 2510
"""
from __future__ import annotations

import asyncio
from urllib.parse import quote

from fastapi import APIRouter, Query
from fastapi.responses import PlainTextResponse, StreamingResponse

from app.api import deps
from app.core.config import SETTINGS
from app.core.errors import AppError, NotFound
from app.core.security import CurrentUser, assert_session_access
from app.core.sse import SSE_HEADERS, stream_blocking
from app.schemas.chat import (ChatIn, ChatOut, PendingListOut,
                              SessionCreateIn)
from app.services import chat_service

router = APIRouter(prefix="/api", tags=["对话"])


# ---------------- 问答 ----------------
@router.post("/chat", response_model=ChatOut, response_model_exclude_none=True,
             summary="问答（一次性返回）")
def chat(body: ChatIn, user: CurrentUser):
    """保留原接口：迁移期前端不改，先让新服务跑在旧调用上（灰度/对照）。"""
    return chat_service.run_turn(body, user)


@router.post("/chat/stream", summary="问答（SSE 流式）",
             response_class=StreamingResponse,
             responses={200: {"content": {"text/event-stream": {}}}})
async def chat_stream(body: ChatIn, user: CurrentUser):
    """思考过程 -> 增量文本 -> 终态。

    为什么不用 EventSource：它是 GET，塞不下 text/db/correct_msg_id。
    前端用 fetch + ReadableStream 读（见 MIGRATION.md §4），Cookie 照常带。
    """
    # prepare_turn 里有 SQLite 同步调用；放到线程里，别占事件循环。
    # 失败仍会在开流前抛出，保持 400/403/404 的 HTTP 语义。
    prepared = await asyncio.to_thread(chat_service.prepare_turn, body, user)

    slots = deps.stream_slots()
    if not await slots.acquire():
        raise AppError("流式问答并发已满，请稍后重试", status=503,
                       headers={"Retry-After": "2"})

    upstream = stream_blocking(
        lambda: chat_service.stream_turn(body, user, prepared),
        heartbeat=SETTINGS.sse_heartbeat_s,
        timeout=SETTINGS.sse_turn_timeout_s)

    async def _guard():
        try:
            async for chunk in upstream:
                yield chunk
        finally:
            slots.release()      # 正常结束 / 客户端断开 都会走到这里

    return StreamingResponse(
        _guard(), media_type="text/event-stream; charset=utf-8",
        headers=SSE_HEADERS)


# ---------------- 会话 ----------------
@router.get("/sessions", summary="会话列表（boss 可见全部）")
def list_sessions(user: CurrentUser):
    uid = None if user.get("role") == "boss" else user["id"]
    return {"sessions": deps.store().list_sessions(user_id=uid)}


@router.post("/sessions", summary="新建会话")
def create_session(body: SessionCreateIn, user: CurrentUser):
    sid = deps.store().create_session(body.title, user_id=user["id"])
    return {"ok": True, "session_id": sid}


@router.get("/sessions/{sid}", summary="会话消息")
def get_session(sid: str, user: CurrentUser):
    assert_session_access(sid, user)
    # 线格式保持不变：前端读的是 j.messages，不是裸数组
    return {"session_id": sid, "messages": deps.store().list_messages(sid)}


@router.delete("/sessions/{sid}", summary="删除会话（含冷存档）")
def delete_session(sid: str, user: CurrentUser):
    from platform_app import transcript

    if deps.store().get_session(sid) is None:
        raise NotFound("会话不存在")
    assert_session_access(sid, user)
    deps.store().delete_session(sid)
    try:
        transcript.delete_session_files(sid)
    except Exception:  # noqa: BLE001  冷存档缺失不应阻塞删除
        pass
    return {"ok": True}


@router.get("/sessions/{sid}/traces", summary="本轮运行轨迹")
def session_traces(sid: str, user: CurrentUser):
    assert_session_access(sid, user)
    return {"session_id": sid, "traces": deps.store().list_turn_traces(sid)}


@router.get("/sessions/{sid}/export", summary="导出会话（md / jsonl）")
def export_session(sid: str, user: CurrentUser,
                   fmt: str = Query("md", alias="format")):
    from platform_app import transcript

    assert_session_access(sid, user)
    if fmt.lower() == "jsonl":
        text, filename = transcript.export_jsonl(deps.store(), sid)
        media = "application/x-ndjson; charset=utf-8"
    else:
        text, filename = transcript.export_markdown(deps.store(), sid)
        media = "text/markdown; charset=utf-8"
    return PlainTextResponse(text, media_type=media, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


# ---------------- 写操作闸门 ----------------
@router.get("/pending", response_model=PendingListOut,
            summary="待确认的写操作")
def pending(user: CurrentUser, session_id: str | None = Query(None)):
    # 线格式必须是 {"pending": [...]}：前端读 d.pending（index.html:695），
    # 返回裸数组会让待确认项在刷新后整块消失。
    if not session_id:
        return {"pending": []}
    try:
        assert_session_access(session_id, user)
    except AppError:
        # 不泄露"别人有没有待确认"：无权时返回空表而不是 403
        return {"pending": []}
    return {"pending": deps.gate().list(session_id)}


@router.post("/confirm/{pid}", summary="确认并执行写操作")
def confirm(pid: str, user: CurrentUser):
    """必须幂等：gate.claim() 用 UPDATE ... WHERE status='PENDING' 原子抢占，
    rowcount==1 才执行。两人同时点确认也只会跑一次（实测 A 成功、B 被拦）。"""
    from platform_app.server import do_confirm

    return do_confirm(pid, user=user)


@router.post("/cancel/{pid}", summary="取消待确认写操作")
def cancel(pid: str, user: CurrentUser):
    from platform_app.server import do_cancel

    return do_cancel(pid, user=user)
