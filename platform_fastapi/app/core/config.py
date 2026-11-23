# -*- coding: utf-8 -*-
"""集中配置：所有可变项一处声明。

读取语义与现有 server.py 的 `_env_int()` 完全一致：
    系统环境变量 > agent-plugins/.env > 代码默认值
不引入 pydantic-settings，因为 .env 的加载有自己的规则（只补缺、不覆盖），
换一套加载器最容易悄悄改变优先级——迁移期最不该动的就是配置。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

# app/core/config.py -> platform_fastapi -> agent-plugins
AGENT_ROOT = Path(__file__).resolve().parents[3]
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

from platform_app import auth as authmod  # noqa: E402  复用 .env 读取

_DOTENV = authmod.read_dotenv()


def env(name: str, default: str = "") -> str:
    if os.environ.get(name):
        return os.environ[name]
    return _DOTENV.get(name) or default


def env_int(name: str, default: int, minimum: int | None = None) -> int:
    try:
        v = int(str(env(name, str(default))).strip() or default)
    except (TypeError, ValueError):
        v = default
    return max(minimum, v) if minimum is not None else v


def env_bool(name: str, default: bool = False) -> bool:
    return str(env(name, "1" if default else "0")).strip().lower() in (
        "1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # --- 服务 ---
    host: str = env("PLATFORM_HOST", "127.0.0.1")
    port: int = env_int("PLATFORM_PORT", 8800)
    # uvicorn 的并发上限替代 BoundedHTTPServer 的信号量（超限直接 503）
    max_workers: int = env_int("PLATFORM_MAX_WORKERS", 32, minimum=2)
    # SSE 长连接单独配额：一轮问答就是一条长连接，不能和普通 API 抢坑位
    max_streams: int = env_int("PLATFORM_MAX_STREAMS", 8, minimum=1)

    # --- 请求体上限（与 server.py:63 同名同默认）---
    max_body_mb: int = env_int("PLATFORM_MAX_BODY_MB", 2)
    max_upload_mb: int = env_int("PLATFORM_MAX_UPLOAD_MB", 20)
    max_text_chars: int = env_int("PLATFORM_MAX_TEXT_CHARS", 4000)

    # --- 业务开关 ---
    demo_login: bool = env_bool("PLATFORM_DEMO_LOGIN", True)
    # demo: 不连库不调 LLM，按固定阶段伪造流（给前端联调用）
    # legacy: 直接调用现有 handle_chat()
    chat_backend: str = env("PLATFORM_CHAT_BACKEND", "legacy")

    # --- 目录 ---
    data_dir: str = env("PLATFORM_DATA_DIR", str(AGENT_ROOT / "data" / "platform"))
    index_html: str = str(Path(__file__).resolve().parents[2].parent
                          / "platform_app" / "index.html")

    # --- SSE ---
    sse_heartbeat_s: float = 15.0   # 注释帧间隔，防 nginx/浏览器 60s 空闲断流
    sse_turn_timeout_s: float = 180.0

    @property
    def max_body_bytes(self) -> int:
        return max(64 * 1024, self.max_body_mb * 1024 * 1024)

    @property
    def max_upload_bytes(self) -> int:
        return max(1024 * 1024, self.max_upload_mb * 1024 * 1024)


SETTINGS = Settings()

# 旧 platform_app/server.py 只读 os.environ（不读 .env），而新服务按
# env > .env > 默认 解析。把最终值回填，保证两边指向同一个平台库；
# 不设置时就是默认目录，行为不变。
os.environ.setdefault("PLATFORM_DATA_DIR", SETTINGS.data_dir)
