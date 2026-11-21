# -*- coding: utf-8 -*-
"""kb 插件的路径引导：把 agent-plugins 根目录补进 sys.path。

与 e2s/_paths.py 同思路，但 kb 不依赖 excel2mysql 核心——
知识库是自包含的：文档入库 + 向量检索 + SQLite 存储，全部在插件目录内完成。
"""
import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGINS_DIR = os.path.dirname(PLUGIN_DIR)          # .../agent-plugins/plugins
AGENT_ROOT = os.path.dirname(PLUGINS_DIR)          # .../agent-plugins

# 知识库工作目录：data/kb/（SQLite 库 + 可选缓存）；导入源默认 data/uploads
DEFAULT_DATA_DIR = os.path.join(AGENT_ROOT, "data")
DEFAULT_KB_DIR = os.path.join(DEFAULT_DATA_DIR, "kb")
DEFAULT_UPLOAD_DIR = os.path.join(DEFAULT_DATA_DIR, "uploads")


def _bootstrap():
    if AGENT_ROOT not in sys.path:
        sys.path.insert(0, AGENT_ROOT)


_bootstrap()


def fix_stdio():
    """stdout/stderr 切 UTF-8（契约第 5 节：stdout 只能是一行合法 JSON）。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def read_env_value(name):
    """读 agent-plugins/.env 里的单个配置（环境变量优先）。"""
    if os.environ.get(name):
        return os.environ[name]
    p = os.path.join(AGENT_ROOT, ".env")
    try:
        with open(p, encoding="utf-8-sig", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                else:
                    continue
                if k.strip() == name:
                    return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""
