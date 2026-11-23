# -*- coding: utf-8 -*-
"""无 socket 的 Handler 适配器：复用旧服务里的"端点级"实现。

背景：
    `_import_preview / _import_commit / _learning_turn / _learning_approve /
    _knowledge_stats / _knowledge_rebuild` 目前仍是 `Handler` 的实例方法。
    迁移文档要求把它们抽成 services 纯函数，但那是下一步；在抽取完成前，
    如果直接复制一份实现，新旧两份会立刻漂移。

做法：
    继承 `Handler`，但**不调用** `BaseHTTPRequestHandler.__init__`（它会
    绑定 socket、读 rfile）。只覆写 `_send_json`，把原本写到 wfile 的响应
    捕获成 `(payload, status)`。每次调用新建实例，线程安全。

边界：
    - 这是过渡层，不是分层终点；`Phase 3.5` 会把方法抽到
      `platform_app/services/*.py`，届时本文件删除。
    - 只允许调用"不依赖 self.headers/rfile/wfile"的方法；新增方法前先确认。
"""
from __future__ import annotations

import logging
from typing import Any

from app.core import config as _config  # noqa: F401  先把 AGENT_ROOT 放进 sys.path
from platform_app.server import Handler

log = logging.getLogger("platform.legacy_bridge")


class _CaptureHandler(Handler):
    """不初始化 socket 的 Handler；只用于调用纯逻辑方法。"""

    def __init__(self):  # noqa: D401  (故意不调用 super().__init__)
        self._payload: Any = None
        self._status: int = 200
        self._resp_headers: list[tuple[str, str]] | None = None

    # ---- 响应捕获 ----
    def _send_json(self, obj, code=200, headers=None):  # noqa: A003
        self._payload = obj
        self._status = int(code)
        self._resp_headers = headers
        return obj

    def _send_text(self, text, content_type="text/plain; charset=utf-8",
                   filename=None):
        self._payload = {"ok": True, "text": text}
        self._status = 200
        self._resp_headers = [("Content-Type", content_type)]
        return self._payload

    def _redirect(self, location, headers=None):
        self._payload = {"ok": True, "redirect": location}
        self._status = 302
        self._resp_headers = headers
        return self._payload

    def _internal_error(self, where, exc):
        log.error("legacy %s failed: %s", where, exc)
        self._payload = {"ok": False, "error": "内部错误", "code": "INTERNAL"}
        self._status = 500
        return self._payload


def call(method: str, *args: Any, **kwargs: Any):
    """调用 Handler 方法，返回 `(payload, status, headers)`。

    方法若没有调用 `_send_json`（例如 `_knowledge_stats` 返回 list），
    则把返回值当 payload，状态码 200。
    """
    h = _CaptureHandler()
    try:
        ret = getattr(h, method)(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        # 旧 do_POST 也是"内部错误"500；这里保持一致，不把堆栈漏给前端
        log.exception("legacy bridge %s failed", method)
        return ({"ok": False, "error": "内部错误", "code": "INTERNAL",
                 "where": method}, 500, None)
    if h._payload is not None:
        return h._payload, h._status, h._resp_headers
    return ret, 200, None
