# -*- coding: utf-8 -*-
"""服务层回归：单例、失败留痕、SSE 配额、CSRF、契约模型。

运行：
    python -m unittest discover -s platform_fastapi/tests -v

不依赖 pytest/httpx；用临时目录，不碰真实平台库。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]      # platform_fastapi/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="fapi_unit_")
os.environ["PLATFORM_DATA_DIR"] = os.path.join(_TMP, "data")
os.environ["PLATFORM_TRANSCRIPT_DIR"] = os.path.join(_TMP, "tx")
os.environ.setdefault("PLATFORM_CHAT_BACKEND", "legacy")
# 失败留痕测试会故意抛异常；日志已断言，不必把 traceback 刷到测试输出
logging.disable(logging.CRITICAL)

import app.core.config  # noqa: E402,F401  先设置 AGENT_ROOT
import platform_app.server as legacy  # noqa: E402
from app.api import deps  # noqa: E402
from app.core.concurrency import StreamSlots  # noqa: E402
from app.core.csrf import _is_cross_site  # noqa: E402
from app.core.jsonx import json_response  # noqa: E402
from app.schemas.auth import PasswordIn  # noqa: E402
from app.schemas.chat import ChatIn, PendingListOut  # noqa: E402
from app.services import chat_service  # noqa: E402
from starlette.requests import Request  # noqa: E402


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


class TestSingletons(unittest.TestCase):
    def test_same_store_as_legacy(self):
        self.assertIs(deps.store(), legacy.STORE)
        self.assertIs(deps.gate(), legacy.GATE)
        self.assertIs(deps.cache(), legacy.CACHE)
        self.assertIs(deps.throttle(), legacy.LOGIN)


class TestFailureTrace(unittest.TestCase):
    def test_failed_turn_is_recorded(self):
        user = legacy.STORE.get_user("u_boss")
        sid = legacy.STORE.create_session("unit-fail", user_id=user["id"])
        original = legacy.handle_chat
        legacy.handle_chat = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("unit boom"))
        try:
            with self.assertRaises(RuntimeError):
                chat_service.run_turn(ChatIn(session_id=sid, text="hello"), user)
        finally:
            legacy.handle_chat = original
        traces = legacy.STORE.list_turn_traces(sid)
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["status"], "error")


class TestStreamSlots(unittest.TestCase):
    def test_capacity_and_release(self):
        slots = StreamSlots(2)

        async def run():
            self.assertTrue(await slots.acquire())
            self.assertTrue(await slots.acquire())
            self.assertFalse(await slots.acquire())
            slots.release()
            self.assertTrue(await slots.acquire())
            slots.release()
            slots.release()
            self.assertEqual(slots.active, 0)

        asyncio.run(run())


class TestCSRF(unittest.TestCase):
    @staticmethod
    def _req(origin: str, host: str = "127.0.0.1:8000"):
        return Request({
            "type": "http", "method": "POST", "path": "/api/chat",
            "headers": [(b"host", host.encode()),
                        (b"origin", origin.encode())],
        })

    def test_cross_site(self):
        self.assertTrue(_is_cross_site(self._req("http://evil.example")))
        self.assertTrue(_is_cross_site(self._req("null")))
        self.assertFalse(_is_cross_site(self._req("http://127.0.0.1:8000")))

    def test_missing_origin_allowed(self):
        req = Request({"type": "http", "method": "POST", "path": "/",
                       "headers": [(b"host", b"127.0.0.1:8000")]})
        self.assertFalse(_is_cross_site(req))


class TestSchemas(unittest.TestCase):
    def test_password_accepts_confirm(self):
        p = PasswordIn(new_password="abcdef", confirm="abcdef")
        self.assertEqual(p.confirm, "abcdef")

    def test_pending_list_shape(self):
        self.assertEqual(PendingListOut(pending=[]).model_dump(),
                         {"pending": []})


class TestJson(unittest.TestCase):
    def test_non_serializable_falls_back_to_str(self):
        resp = json_response({"x": object()}, 200)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"<object", resp.body)


if __name__ == "__main__":
    unittest.main()
