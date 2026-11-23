# -*- coding: utf-8 -*-
"""对话与会话管理模型 + SSE 事件模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.auth import ORMModel, StrictModel


class ChatIn(StrictModel):
    session_id: str | None = Field(default=None, max_length=64)
    text: str = Field(min_length=1, max_length=4000)
    db: str | None = Field(default=None, max_length=64,
                           description="库选择器；只影响 nl2s/dml")
    correct_msg_id: int | None = Field(default=None,
                                       description="对某条历史回答纠错")


class SessionCreateIn(StrictModel):
    title: str = Field(default="", max_length=80)


class SessionOut(ORMModel):
    id: str
    title: str | None = None
    created_at: float
    updated_at: float


class MessageOut(ORMModel):
    id: int
    role: str
    content: str | None = None
    meta: dict | None = None
    created_at: float


class ChatOut(ORMModel):
    """只声明前端**确定**会读的字段，其余靠 extra=allow 透传。"""

    ok: bool = True
    answer: str | None = None
    session_id: str | None = None
    trace_id: str | None = None
    sql: str | None = None
    rows: list[dict] | None = None


class PendingOut(ORMModel):
    id: str
    plugin: str
    question: str | None = None
    preview: dict | None = None
    created_at: float
    expires_in: int
    status: str = "PENDING"


class PendingListOut(ORMModel):
    """迁移期必须保留 `{"pending": [...]}` 顶层键。

    旧前端读的是 `d.pending`（index.html:695），直接返回裸数组会让
    "待确认写操作"在刷新后整块消失——接口没错，但用户看不到。
    """

    pending: list[PendingOut] = Field(default_factory=list)


# ---------------- SSE 事件 ----------------
class StageData(BaseModel):
    """思考过程中的一步。前端据此渲染"检查语义层 → 选表 → 生成 SQL"。"""

    model_config = ConfigDict(extra="allow")

    stage: str
    label: str
    ms: int = 0
    status: Literal["running", "ok", "skip", "fail"] = "ok"


class StreamHello(BaseModel):
    session_id: str
    trace_id: str


class StreamDone(BaseModel):
    ok: bool = True
    session_id: str | None = None
    trace_id: str | None = None
    elapsed_ms: int = 0
    buffered: bool = Field(
        default=False,
        description="真：前端应丢弃流里的增量文本，用 done 里的 answer 覆盖")


class StreamError(BaseModel):
    ok: bool = False
    error: str
    code: str = "STREAM_FAILED"


def as_dict(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(exclude_none=True)
