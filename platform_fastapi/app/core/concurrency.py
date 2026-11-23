# -*- coding: utf-8 -*-
"""并发闸门：替代 BoundedHTTPServer 的"满了直接 503"。

原实现（server.py:2891）用 BoundedSemaphore 卡线程数，满了立刻回 503，
而不是排队——"快速失败"比"等 120 秒再超时"对用户更有用。uvicorn 的
--limit-concurrency 也会 503，但它对 SSE 一样计数：一条长连接占一个坑，
8 个人同时对话就把 API 打满。所以这里分两个池子。

为什么不用 asyncio.Semaphore：
    `if sem.locked()` 与 `await sem.acquire()` 之间有 await 点，两个请求同时
    到达会都通过检查、后一个排队等待，违背"满了立刻 503"。这里用整数计数，
    检查与自增之间没有 await，天然原子（单事件循环）。
"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse


class ConcurrencyGate(BaseHTTPMiddleware):
    def __init__(self, app, max_concurrent: int = 32):
        super().__init__(app)
        self._max = max_concurrent
        self._active = 0

    async def dispatch(self, request: Request, call_next):
        if self._active >= self._max:
            return JSONResponse(
                {"ok": False, "error": "busy", "retry_after": 2},
                status_code=503, headers={"Retry-After": "2"})
        self._active += 1
        try:
            # call_next 在响应头就绪时返回；SSE 的正文在中间件之外继续流，
            # 所以长连接不会一直占着这个池子（它有 StreamSlots 单独配额）。
            return await call_next(request)
        finally:
            self._active = max(0, self._active - 1)


class StreamSlots:
    """SSE 专用配额。

    必须和 ConcurrencyGate 分开，否则一个 60s 的对话会顶掉 8 个普通 API 请求。
    """

    def __init__(self, n: int = 8):
        self._n = max(1, int(n))
        self._active = 0

    async def acquire(self) -> bool:
        if self._active >= self._n:
            return False
        self._active += 1
        return True

    def release(self) -> None:
        if self._active > 0:
            self._active -= 1

    @property
    def active(self) -> int:
        return self._active
