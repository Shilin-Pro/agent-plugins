# -*- coding: utf-8 -*-
"""进程级单例：直接复用旧服务已经建好的 Store / Gate / QueryCache / 限速。

为什么不再新建一套：
    旧 `platform_app.server` 在 import 时就建了 `STORE/GATE/CACHE/LOGIN`，
    新服务如果自己再 `Store(...)`，同一 SQLite 文件会有两个连接、两把
    threading.RLock（互不串行化），`/api/pending` 与 `do_confirm` 还可能
    看到不同的确认队列；改 `PLATFORM_DATA_DIR` 时更会直接分叉。

    迁移期最安全的做法是"只有一个实例"：新路由和旧 Handler 共用同一份。
    横向扩容仍受限于 Gate/QueryCache 是进程内状态（workers 只能 1），
    这一点没有改变。
"""
from __future__ import annotations

import threading

from app.core.config import SETTINGS
from app.core.concurrency import StreamSlots
from platform_app import auth as authmod

_lock = threading.Lock()
_store = None
_gate = None
_cache = None
_throttle = None
_slots: StreamSlots | None = None


def store():
    global _store
    if _store is None:
        with _lock:
            if _store is None:
                # 唯一真源：旧服务模块级 STORE（含建库、种子用户、迁移）
                from platform_app import server as servermod
                _store = servermod.STORE
    return _store


def gate():
    global _gate
    if _gate is None:
        with _lock:
            if _gate is None:
                from platform_app import server as servermod
                _gate = servermod.GATE
    return _gate


def cache():
    global _cache
    if _cache is None:
        with _lock:
            if _cache is None:
                from platform_app import server as servermod
                _cache = servermod.CACHE
    return _cache


def throttle() -> "authmod.LoginThrottle":
    """登录失败限速。必须与旧服务共享，否则两套计数器各自放行。"""
    global _throttle
    if _throttle is None:
        with _lock:
            if _throttle is None:
                from platform_app import server as servermod
                _throttle = servermod.LOGIN
    return _throttle


def stream_slots() -> StreamSlots:
    global _slots
    if _slots is None:
        with _lock:
            if _slots is None:
                _slots = StreamSlots(SETTINGS.max_streams)
    return _slots
