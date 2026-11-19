# -*- coding: utf-8 -*-
"""角色与插件权限。

为什么按角色控制插件而不是按提示词：
提示词能被"哄"出来，代码不能。老板才该有写权限，客服只该能查。
这是硬策略：在主 LLM 决策之前就把插件清单裁掉——LLM 根本看不到没权限的插件。
"""

# 角色 -> 允许的插件
ROLE_PLUGINS = {
    "boss":     ["e2s", "nl2s", "dml"],   # 全部
    "analyst":  ["nl2s"],                 # 只能查数
    "cs":       ["nl2s"],                 # 客服：查订单状态
    "ops":      ["nl2s", "dml"],          # 运营：查数 + 改订单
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
    "boss":    ["chat", "dashboard", "audit", "saved", "kb", "monitor"],
    "analyst": ["chat", "dashboard", "kb"],
    "ops":     ["chat", "audit"],
    "cs":      ["chat"],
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


def view(role):
    return {
        "role": role,
        "label": ROLE_LABEL.get(role or "", role or ""),
        "plugins": allowed_plugins(role),
        "pages": allowed_pages(role),
        "tasks": ROLE_TASKS.get(role or "cs"),
    }