# -*- coding: utf-8 -*-
"""dml 插件：固化写操作。LLM 只能选 template + 填参数，永远不能提供 SQL。"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))          # agent-plugins/
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
_CORE = (os.environ.get("EXCEL2MYSQL_DIR")
         or os.environ.get("E2S_CORE_DIR")
         or os.path.join(os.path.dirname(_ROOT), "excel2mysql"))
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)

import json  # noqa: E402

import excel2mysql as core  # noqa: E402
from pluginlib import envelope, validate  # noqa: E402
from plugins.dml import executor as ex  # noqa: E402

MANIFEST = json.load(open(os.path.join(_HERE, "manifest.json"), encoding="utf-8"))
REG_PATH = os.path.join(_HERE, "registries", "tasks.json")


def _registry():
    """加载模板并强制 lint。模板写错时拒绝运行，不等到线上才发现。"""
    reg = ex.load_registry(REG_PATH)
    from plugins.dml.lint import lint_template
    bad = []
    for name, spec in (reg.get("tasks") or {}).items():
        errs, _ = lint_template(name, spec)
        if errs:
            bad.append("%s: %s" % (name, "；".join(errs)))
    if bad:
        raise ex.DmlError(
            "TEMPLATE_UNSAFE",
            "模板不合格，已拒绝运行：" + " | ".join(bad),
            "跑 python -m plugins.dml.lint 看详细原因")
    return reg


def _list_tasks(reg):
    return ex.list_tasks(reg)


def _run(params, ctx):
    ctx = ctx or {}
    db = (params.get("db") or "").strip()
    task = (params.get("task") or "").strip()
    tparams = params.get("params") or {}
    # 安全：默认永远 dry_run，必须显式传 False 才真写
    dry_run = params.get("dry_run", True)
    if dry_run is None:
        dry_run = True

    # 特殊任务：列模板（不写库）
    if task in ("list_tasks", "__list__"):
        reg = _registry()
        return envelope.ok({"tasks": _list_tasks(reg)},
                           plugin="dml", version=MANIFEST["version"])

    reg = _registry()
    known = reg.get("tasks") or {}

    # 别名归一化：主 LLM 可能说「发货」「订单号」「当前状态」
    from plugins.dml import alias as aliasmod
    task2, terr = aliasmod.normalize_task(task, known)
    if terr:
        return envelope.fail(
            "BAD_PARAMS", terr,
            "可用模板：%s" % "、".join(sorted(known)),
            plugin="dml", version=MANIFEST["version"])
    task = task2
    spec = known[task]
    tparams, dropped, overridden, fuzzy = aliasmod.normalize_params(task, tparams, spec)

    try:
        engine = core.make_engine(db)
    except Exception as e:  # noqa: BLE001
        return envelope.fail("DB_UNAVAILABLE", "连不上数据库 %s: %s" % (db, e),
                             "检查 MYSQL_* 配置", plugin="dml",
                             version=MANIFEST["version"])

    try:
        r = ex.execute(db, task, spec, tparams, engine, dry_run=bool(dry_run))
    except ex.DmlError as e:
        return envelope.fail(e.code, e.message, e.hint,
                             plugin="dml", version=MANIFEST["version"])
    except Exception as e:  # noqa: BLE001
        return envelope.fail("INTERNAL", "%s: %s" % (type(e).__name__, e),
                             plugin="dml", version=MANIFEST["version"])

    if dry_run:
        r["note"] = "这是预演，未写库。确认无误后传 dry_run=false 执行。"
    r["resolved_task"] = task
    if dropped:
        r["dropped_params"] = dropped
    if overridden:
        r["overridden_params"] = overridden
    if fuzzy:
        r["fuzzy_params"] = fuzzy
    return envelope.ok(r, plugin="dml", version=MANIFEST["version"])


run = validate.guarded(MANIFEST, _run)