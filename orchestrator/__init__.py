# -*- coding: utf-8 -*-
"""orchestrator —— 主 LLM 调度器。

只做三件事：读 manifest 生成工具定义 / 让主 LLM 决策 / 分发到插件并二次总结。
不解析 Excel，不生成 SQL，不含任何表名、字段名、业务规则。
"""
__version__ = "1.0.0"
