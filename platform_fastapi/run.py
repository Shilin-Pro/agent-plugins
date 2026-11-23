# -*- coding: utf-8 -*-
"""启动入口。

为什么固定 1 个 worker：
    Gate（写操作闸门）、QueryCache、LoginThrottle 都是**进程内**状态。
    开 4 个 worker 等于 4 份互不可见的闸门——两个请求打到不同进程，
    乐观锁/幂等全失效。要横向扩容，先把这三者挪到 SQLite/Redis，
    再谈 --workers。这条在 MIGRATION.md §6 里也写了。
"""
from __future__ import annotations

import logging
import sys

import uvicorn

from app.core.config import SETTINGS


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%H:%M:%S",
    )
    print(f"[boot] http://{SETTINGS.host}:{SETTINGS.port}  "
          f"docs=http://{SETTINGS.host}:{SETTINGS.port}/api/docs  "
          f"backend={SETTINGS.chat_backend}")
    uvicorn.run(
        "app.main:app",
        host=SETTINGS.host,
        port=SETTINGS.port,
        workers=1,
        reload=False,
        # 请求之间的空闲连接保留 75s（给前端复用连接留余量）。
        # 注意：这不控制进行中的 SSE——长连接由 SETTINGS.sse_turn_timeout_s
        # 控制，keep-alive 只作用于"两个请求之间"的空闲连接。
        timeout_keep_alive=75,
        access_log=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
