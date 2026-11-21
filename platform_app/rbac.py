# -*- coding: utf-8 -*-
"""角色与插件权限。

为什么按角色控制插件而不是按提示词：
提示词能被"哄"出来，代码不能。老板才该有写权限，客服只该能查。
这是硬策略：在主 LLM 决策之前就把插件清单裁掉——LLM 根本看不到没权限的插件。
"""

# 角色 -> 允许的插件
ROLE_PLUGINS = {
    # kb 是只读检索（制度/流程/文档），四类角色都能在对话里用；
    # 导入文档会写库，仍由 Gate 人工确认闸门兜底（gate.WRITE_PLUGINS）。
    "boss":     ["e2s", "nl2s", "dml", "kb"],   # 全部
    "analyst":  ["nl2s", "kb"],                 # 查数 + 文档
    "cs":       ["nl2s", "kb"],                 # 客服：查订单状态 + 制度问答
    "ops":      ["nl2s", "dml", "kb"],          # 运营：查数 + 改订单 + 文档
}

# 角色 -> 能做哪些写操作模板（None = 全部）
ROLE_TASKS = {
    "boss":    None,
    "ops":     ["order_ship", "order_remark_append", "refund_finish"],
    "analyst": [],
    "cs":      [],
}

# 角色 -> 能看哪些页面
ROLE_PAGES = {
    # import = Excel 导入页。放 e2s 权限的位置：能导入就能改库结构，
    # 目前只有 boss 有 e2s，所以导入页也只在 boss 侧出现。
    "boss":    ["chat", "dashboard", "audit", "saved", "kb", "monitor", "import"],
    "analyst": ["chat", "dashboard", "kb"],
    "ops":     ["chat", "audit"],
    "cs":      ["chat"],
}

# 角色 -> 能查哪些库（None = 不限）。
# 现在全是 None，是因为还没有"按库分区"的业务约定；保留这一层是为了让
# 缓存快路径、插件分发、知识库三处都有统一的判断入口（审计 C5：
# 权限只在入口生效，旁路很松）。要收紧时只改这里 + 配 PLATFORM_ROLE_DBS。
ROLE_DBS = {
    "boss": None,
    "analyst": None,
    "cs": None,
    "ops": None,
}

ROLE_LABEL = {
    "boss": "老板",
    "analyst": "数据分析",
    "cs": "客服",
    "ops": "运营",
}


def allowed_plugins(role):
    return list(ROLE_PLUGINS.get(role or "cs", []))


def allowed_pages(role):
    return list(ROLE_PAGES.get(role or "cs", ["chat"]))


def can_use_plugin(role, plugin):
    return plugin in allowed_plugins(role)


def can_run_task(role, task):
    """写操作模板级权限。"""
    tasks = ROLE_TASKS.get(role or "cs")
    if tasks is None:
        return True
    return task in (tasks or [])


def can_use_db(role, db):
    """库级权限。三处必须都调它：入口分发、缓存快路径、知识库沉淀。

    只做入口校验是不够的——缓存命中时直接执行存下来的 SQL，根本不经过
    LLM 决策，库级越权就从这里漏（审计 C5）。
    """
    allowed = ROLE_DBS.get(role or "cs")
    if allowed is None:
        return True
    return (db or "") in allowed


def can_manage_kb(role):
    """知识库写能力（沉淀/删除他人沉淀/采集监控）。

    2026-11-21 平台审查 S-01：以前 /api/kb/* 只按"能看 kb 页面"授权，
    analyst/cs 也能 promote（verified=1）和删别人的沉淀，把只读页面
    升级成了知识库管理面，还绕过了写操作确认闸门。
    知识库是共享语义资产，写权限收口到 boss/ops。
    """
    return (role or "") in ("boss", "ops")


def view(role):
    return {
        "role": role,
        "label": ROLE_LABEL.get(role or "", role or ""),
        "plugins": allowed_plugins(role),
        "pages": allowed_pages(role),
        "tasks": ROLE_TASKS.get(role or "cs"),
    }