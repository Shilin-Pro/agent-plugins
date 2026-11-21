# -*- coding: utf-8 -*-
"""路径常量。所有目录推导集中在这里，其它模块不许再手写路径。"""
import os
import sys

ORCH_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(ORCH_DIR)                  # agent-plugins/
WORKSPACE = os.path.dirname(PROJECT_ROOT)                  # 工作区根
PLUGINS_ROOT = os.path.join(PROJECT_ROOT, "plugins")
DATA_DIR = os.environ.get("AGENT_DATA_DIR") or os.path.join(PROJECT_ROOT, "data")
# CATALOG_DIR 允许环境变量覆盖（README/.env.example 承诺过；以前只硬编码，
# 导致 orchestrator 与 nl2s 插件读到不同 catalog —— 2026-11-21 契约审查 C-12）。
CATALOG_DIR = os.environ.get("CATALOG_DIR") or os.path.join(DATA_DIR, "catalog")
RUNS_DIR = os.path.join(ORCH_DIR, "runs")

# excel2mysql 复用目录（core._call_llm / .env 从这里来）
E2M_DIR = os.environ.get("EXCEL2MYSQL_DIR") or os.path.join(WORKSPACE, "excel2mysql")


def ensure_import_path():
    """把 agent-plugins/ 放进 sys.path，使 pluginlib 可 import。"""
    for p in (PROJECT_ROOT, ORCH_DIR):
        if p not in sys.path:
            sys.path.insert(0, p)
