# -*- coding: utf-8 -*-
"""兼容层：分析能力已移到 `orchestrator.analysis`。

为什么搬走：以前 `orchestrator/main.py` 反向 `from platform_app import analysis`，
编排层依赖平台层，分层倒置（审计 C3）。现在方向是 platform_app -> orchestrator。

保留这个文件是为了不破坏既有 import（server.py、外部脚本、旧测试）。
新代码请直接用 `from orchestrator import analysis`。
"""
from orchestrator.analysis import (  # noqa: F401
    ANALYZE_ROWS,
    ANALYSIS_SYSTEM,
    _payload,
    analyze,
    needs_analysis,
)
