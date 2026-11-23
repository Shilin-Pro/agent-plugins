# -*- coding: utf-8 -*-
"""与旧 `_send_json` 对齐的 JSON 响应。

旧 Handler 用 `json.dumps(..., default=_json_serial)`，能兜住 Decimal/
datetime 等插件返回值；FastAPI 的 `JSONResponse` 用标准 encoder，遇到这类
值会 500。六个复用旧实现的端点（导入/知识面）统一走这里。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi.responses import Response


def json_response(payload: Any, status: int = 200,
                  headers: dict[str, str] | None = None) -> Response:
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    return Response(content=body, status_code=status,
                    media_type="application/json; charset=utf-8",
                    headers=headers)
