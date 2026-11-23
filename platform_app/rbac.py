# -*- coding: utf-8 -*-
"""角色与插件权限。

为什么按角色控制插件而不是按提示词：
提示词能被"哄"出来，代码不能。老板才该有写权限，客服只该能查。
这是硬策略：在主 LLM 决策之前就把插件清单裁掉——LLM 根本看不到没权限的插件。

库级权限（2026-11-23 修复）
--------------------------
`ROLE_DBS` 以前全是 None，`can_use_db()` 永远返回 True——四级权限里的
库级这一层实际是空实现。现在支持用 `PLATFORM_ROLE_DBS` 配置：

    PLATFORM_ROLE_DBS="boss=*;analyst=excel_import,demo;cs=excel_import"
    PLATFORM_ROLE_DBS='{"boss": null, "analyst": ["excel_import"]}'

`*` / `all` / JSON null 表示不限；`none` / 空值表示禁止该角色查库。
不配置时保持原行为（None=不限），但入口、缓存、看板都会真正调用这层判断，
不再是一个永远放行的空函数。
"""
import json
import os
import re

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
# 默认仍是 None（不改变老部署行为），但可用 PLATFORM_ROLE_DBS 真正收紧；
# 收紧后入口分发、缓存快路径、库选择器、槽沉淀都会走同一个判断。
_DEFAULT_ROLE_DBS = {
    "boss": None,
    "analyst": None,
    "cs": None,
    "ops": None,
}


def _env_value(name):
    """环境变量优先，其次 agent-plugins/.env（只补缺，不覆盖）。"""
    v = os.environ.get(name)
    if v:
        return v
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     ".env")
    try:
        with open(p, encoding="utf-8-sig", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, val = line.split("=", 1)
                elif ":" in line:
                    k, val = line.split(":", 1)
                else:
                    continue
                if k.strip() == name:
                    return val.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _role_db_value(v):
    """配置值 -> None（不限）或库名列表。"""
    if v is None:
        return None
    if isinstance(v, (list, tuple, set)):
        return [str(x).strip() for x in v if str(x).strip()]
    s = str(v).strip()
    if s in ("", "-"):
        return []                     # 显式禁止
    if s.lower() in ("*", "all", "any"):
        return None                   # 显式不限
    if s.lower() in ("none", "null", "no"):
        return []
    return [x.strip() for x in re.split(r"[,，;；]", s) if x.strip()]


def _parse_role_dbs(raw):
    """解析 PLATFORM_ROLE_DBS：JSON 对象或 `role=a,b;role2=c`。"""
    s = (raw or "").strip()
    if not s:
        return {}
    if s.startswith("{"):
        try:
            data = json.loads(s)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): _role_db_value(v) for k, v in data.items()}
    out = {}
    for part in re.split(r"[;；]", s):
        if "=" not in part:
            continue
        role, val = part.split("=", 1)
        role = role.strip()
        if role:
            out[role] = _role_db_value(val)
    return out


def _load_role_dbs():
    merged = dict(_DEFAULT_ROLE_DBS)
    merged.update(_parse_role_dbs(_env_value("PLATFORM_ROLE_DBS")))
    return merged


ROLE_DBS = _load_role_dbs()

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


def allowed_dbs(role):
    """该角色可查的库；None=不限，[]=禁止查库。返回副本，防调用方误改配置。"""
    allowed = ROLE_DBS.get(role or "cs")
    return None if allowed is None else list(allowed)


def can_use_db(role, db):
    """库级权限。三处必须都调它：入口分发、缓存快路径、知识库沉淀。

    只做入口校验是不够的——缓存命中时直接执行存下来的 SQL，根本不经过
    LLM 决策，库级越权就从这里漏（审计 C5）。
    """
    allowed = allowed_dbs(role)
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
        "dbs": allowed_dbs(role),
    }