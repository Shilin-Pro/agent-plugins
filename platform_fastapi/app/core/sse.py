# -*- coding: utf-8 -*-
"""把"阻塞的同步实现"桥成 SSE 流。

为什么不能写成 async def 里直接 yield：
    handle_chat() 里是 sqlite3 + requests（同步阻塞），一次查询 15s。
    在 async def 里直接调用它，会阻塞 uvicorn 的事件循环 —— 42 个路由
    一起卡住（这正是 http.server 时代用 ThreadingHTTPServer 掩盖掉的问题）。
    所以工作放独立线程，事件经 queue 回到事件循环再逐条送出。

断连语义：
    客户端断开后 Starlette 会取消生成器，但**工作线程杀不掉**。
    因此每一轮都必须有超时上限（sse_turn_timeout_s），否则断连的查询
    会一直占着数据库连接和 LLM 配额。
"""
from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Iterable, Optional

_DONE = object()


@dataclass
class SSEEvent:
    event: str                    # stage / delta / result / error / done
    data: dict[str, Any] = field(default_factory=dict)
    id: Optional[int] = None      # 断线重连用；本项目的轮次短，可选

    def frame(self) -> str:
        lines = []
        if self.id is not None:
            lines.append(f"id: {self.id}")
        lines.append(f"event: {self.event}")
        # ensure_ascii=False：中文直接进流，省 1/3 带宽；JSON 里没有裸换行，
        # 不会破坏 SSE 的 "一行一个 data:" 结构。
        lines.append("data: " + json.dumps(self.data, ensure_ascii=False,
                                           default=str))
        return "\n".join(lines) + "\n\n"


def _put(q: "queue.Queue", ev: Any, cancel: threading.Event) -> None:
    """带取消的入队：队列满时等消费者；客户端断开后不再阻塞 worker。"""
    while not cancel.is_set():
        try:
            q.put(ev, timeout=1.0)
            return
        except queue.Full:
            continue


def _run(work: Callable[[], Iterable[SSEEvent]], q: "queue.Queue",
         cancel: threading.Event) -> None:
    try:
        for ev in work():
            if cancel.is_set():
                return
            _put(q, ev, cancel)
    except Exception as exc:  # noqa: BLE001  业务异常转成流内事件，不 500
        _put(q, SSEEvent("error", {"ok": False, "error": str(exc),
                                   "code": "STREAM_FAILED"}), cancel)
    finally:
        _put(q, _DONE, cancel)


async def stream_blocking(work: Callable[[], Iterable[SSEEvent]], *,
                          heartbeat: float = 15.0,
                          timeout: float = 180.0) -> AsyncIterator[str]:
    """work() 在子线程里产出事件；本协程负责心跳与超时。

    heartbeat 用 SSE 注释帧（": ping"）：浏览器/SDK 会忽略它，
    但 nginx、云负载均衡会因此认为连接活跃，不会在 60s 空闲时切流。
    """
    q: "queue.Queue" = queue.Queue(maxsize=2048)
    cancel = threading.Event()
    threading.Thread(target=_run, args=(work, q, cancel), daemon=True,
                     name="sse-worker").start()

    try:
        yield ": stream open\n\n"
        deadline = time.monotonic() + timeout
        seq = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                yield SSEEvent("error", {"ok": False, "code": "TIMEOUT",
                                         "error": "本轮超时，请重试"}).frame()
                return
            try:
                # 单次最多等 heartbeat；同时不能越过 deadline，否则 180s 的
                # 配置实际会拖到 195s。
                ev = await asyncio.to_thread(q.get, True,
                                             min(heartbeat, remaining))
            except queue.Empty:
                yield f": ping {int(time.time())}\n\n"
                continue
            if ev is _DONE:
                return
            seq += 1
            if ev.id is None:
                ev.id = seq
            yield ev.frame()
    finally:
        # 客户端断开 / 正常结束 / 超时都会走到这里：通知 worker 停止入队。
        # handle_chat 本身杀不掉（同步阻塞），但至少不会继续堆积事件。
        cancel.set()


SSE_HEADERS = {
    # 关掉 nginx 的响应缓冲，否则流会被攒成一坨再吐出来
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}
