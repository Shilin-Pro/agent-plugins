# -*- coding: utf-8 -*-
"""统一响应信封：保住 `{"ok": true, ...}` 这个既有契约。

为什么这一层不能省：
    index.html（82KB）里所有 fetch 都按 `if (!j.ok) throw j.error` 判断，
    迁移期一旦把响应改成 `{"data": ...}` 或裸对象，前端每个调用点都要改。
    所以传输层换框架、线格式不动 —— 这是把 42 个路由分两批迁完的前提。
"""
from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ConfigDict

T = TypeVar("T")


class Envelope(BaseModel, Generic[T]):
    """既有的成功/失败信封。

    extra="allow" 很关键：handle_chat() 返回的字典会带 sql / rows / trace_id /
    metric / path / learning_card …（字段随链路变化），写死 response_model 会
    让 FastAPI **静默丢掉**未声明字段，前端拿到的响应就残缺了。
    """

    model_config = ConfigDict(extra="allow")

    ok: bool = True
    error: str | None = None
    detail: Any | None = None


def ok(**kw: Any) -> dict:
    return {"ok": True, **kw}


def err(message: str, **kw: Any) -> dict:
    return {"ok": False, "error": message, **kw}
