# -*- coding: utf-8 -*-
"""知识面路由：沉淀 / 缓存统计 / 自学习审批。

权限按旧服务的页面规则**逐条**挂：
- `/api/kb/*` 需要 `kb` 页面；
- `/api/learning/*`、`/api/knowledge/*` 旧服务不做页面校验，只做角色判断。
不要把 `require_page("kb")` 挂在 router 级：ops 的页面是 ["chat","audit"]，
挂整组会把 ops 的审批/重建直接挡成 403。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.api import deps
from app.core.errors import AppError, Forbidden, NotFound
from app.core.jsonx import json_response
from app.core.security import CurrentUser, require_page
from app.schemas.knowledge import (KnowledgeRebuildIn, LearningApproveIn,
                                   LearningRollbackIn, LearningWithdrawIn,
                                   PatternListOut, PromoteIn)
from app.services import legacy_bridge
from platform_app import qcache as qcachemod
from platform_app import rbac as rbacmod

# 注意：`require_page("kb")` 不能挂在 router 级。
# 旧服务的页面规则只匹配 `/api/kb/` 前缀，`/api/learning/*` 与
# `/api/knowledge/*` 不做页面校验；ops 的角色页是 ["chat","audit"]，
# 挂 router 级会把 ops 的自学习审批直接挡成 403（已实测）。
router = APIRouter(prefix="/api", tags=["知识面"])


def _scope(user: dict) -> str | None:
    """非 boss 只看/只改本角色沉淀（跨角色可见曾是审计项）。

    2026-11-26（P0-3c）：缓存行 scope 存的是权限范围摘要（role+可查库），
    这里必须同口径转换，否则 admin 列表查不到任何沉淀。
    """
    if user.get("role") == "boss":
        return None
    return qcachemod.authz_scope_hash(user.get("role"))


@router.get("/kb/patterns", response_model=PatternListOut,
            summary="高频沉淀 SQL",
            dependencies=[Depends(require_page("kb"))])
def list_patterns(user: CurrentUser, db: str | None = Query(None)):
    items = deps.store().top_patterns(30, scope=_scope(user))
    if db:
        items = [x for x in items if (x.get("db") or "") == db]
    # 旧线格式：{"items": [...], "db": ...}（index.html:1472）
    return {"items": items, "db": db}


@router.delete("/kb/patterns/{pid}", summary="删除沉淀",
               dependencies=[Depends(require_page("kb"))])
def delete_pattern(pid: str, user: CurrentUser):
    if not rbacmod.can_manage_kb(user.get("role")):
        raise Forbidden("你的角色没有知识库管理权限")
    pat = deps.store().get_pattern(pid)
    if not pat:
        raise NotFound("沉淀不存在")
    if user.get("role") != "boss" and (pat.get("scope") or "") != user.get("role"):
        raise Forbidden("不能删除其他角色的沉淀")
    deps.store().delete_pattern(pid)
    return {"ok": True}


@router.get("/kb/stats", summary="缓存命中统计",
            dependencies=[Depends(require_page("kb"))])
def cache_stats(user: CurrentUser, days: int = Query(30, ge=1, le=365)):
    return deps.store().cache_stats(days)


@router.get("/kb/lookup", summary="查一个问题命中了哪条沉淀",
            dependencies=[Depends(require_page("kb"))])
def lookup(user: CurrentUser, q: str = Query("", max_length=200)):
    # scope 必须带：不带就跨角色可见别人的沉淀（审计 P2）
    pat, how = deps.cache().lookup(q, None, scope=user.get("role"))
    return {"hit": bool(pat), "matched_by": how, "pattern": pat}


@router.get("/knowledge/stats", summary="知识库规模（向量块）")
def knowledge_stats(user: CurrentUser):
    # 旧 do_GET：{"ok": True, "items": self._knowledge_stats()}；
    # _knowledge_stats 返回 list（失败时是一条 error 行），不是 _send_json
    items, _status, _headers = legacy_bridge.call("_knowledge_stats")
    return {"ok": True, "items": items}


@router.post("/knowledge/rebuild", summary="重建某库的向量知识")
def knowledge_rebuild(body: KnowledgeRebuildIn, user: CurrentUser):
    if user.get("role") not in ("boss", "ops"):
        raise Forbidden("仅 boss/ops 可重建知识库")
    payload, status, _headers = legacy_bridge.call(
        "_knowledge_rebuild", body.model_dump(), user)
    return json_response(payload, status)


@router.get("/learning/pending", summary="待审批知识卡")
def learning_pending(user: CurrentUser):
    if user.get("role") not in ("boss", "ops"):
        raise Forbidden("仅 boss/ops 可审批知识卡")
    return {"ok": True, "items": deps.store().learning_pending()}


@router.get("/learning/confirmed", summary="已审批知识卡（撤回入口的数据源）")
def learning_confirmed(user: CurrentUser):
    if user.get("role") not in ("boss", "ops"):
        raise Forbidden("仅 boss/ops 可查看已审批知识卡")
    return {"ok": True, "items": deps.store().learning_confirmed()}


@router.post("/learning/approve", summary="审批知识卡（写向量库）")
def learning_approve(body: LearningApproveIn, user: CurrentUser):
    if user.get("role") not in ("boss", "ops"):
        raise Forbidden("仅 boss/ops 可审批知识卡")
    payload, status, _headers = legacy_bridge.call(
        "_learning_approve", body.model_dump(), user)
    return json_response(payload, status)


@router.post("/learning/rollback", summary="回退知识沉淀（运维/脚本，无前端入口）")
def learning_rollback(body: LearningRollbackIn, user: CurrentUser):
    if user.get("role") not in ("boss", "ops"):
        raise Forbidden("仅 boss/ops 可回退知识沉淀")
    if not body.batch_id and not body.log_id:
        raise AppError("必须传 batch_id 或 log_id")
    payload, status, _headers = legacy_bridge.call(
        "_learning_rollback", body.model_dump(exclude_none=True), user)
    return json_response(payload, status)


@router.post("/learning/withdraw", summary="撤回已审批的知识卡（删块 + 失效沉淀）")
def learning_withdraw(body: LearningWithdrawIn, user: CurrentUser):
    """撤销一次审批的正确入口：删掉知识块的规则同时让相关沉淀失效。

    与 rollback 的区别：rollback 只恢复 SQL 四字段，撤不掉向量库里的规则块，
    慢路径仍会按旧卡生成；withdraw 才是"撤回知识"。
    """
    if user.get("role") not in ("boss", "ops"):
        raise Forbidden("仅 boss/ops 可撤回知识卡")
    payload, status, _headers = legacy_bridge.call(
        "_learning_withdraw", body.model_dump(), user)
    return json_response(payload, status)


@router.get("/learning/changes", summary="知识沉淀变更流水（可回溯）")
def learning_changes(user: CurrentUser, batch_id: str | None = Query(None),
                     card_id: int | None = Query(None),
                     pattern_id: int | None = Query(None),
                     limit: int = Query(100, ge=1, le=500)):
    if user.get("role") not in ("boss", "ops"):
        raise Forbidden("仅 boss/ops 可查看变更流水")
    return {"ok": True, "items": deps.store().list_pattern_changes(
        batch_id=batch_id, card_id=card_id, pid=pattern_id, limit=limit)}


@router.get("/kb/candidates", summary="可沉淀的候选问题",
            dependencies=[Depends(require_page("kb"))])
def kb_candidates(user: CurrentUser, days: int = Query(30, ge=1, le=365)):
    from platform_app.server import _kb_candidates   # 纯函数，直接复用
    return {"items": _kb_candidates(days, scope=user.get("role"))}


@router.get("/kb/harvest", summary="采集监控（boss 专享）",
            dependencies=[Depends(require_page("kb"))])
def kb_harvest(user: CurrentUser, days: int = Query(7, ge=1, le=365)):
    # 只读页面不能顺手升格成管理面（审计 S-06）
    if user.get("role") != "boss":
        raise Forbidden("采集监控仅老板可见")
    return deps.store().harvest_stats(days)


@router.post("/kb/promote", summary="手动沉淀一条 SQL（写共享知识库）",
             dependencies=[Depends(require_page("kb"))])
def kb_promote(body: PromoteIn, user: CurrentUser):
    """对应旧 do_POST 内联的 `/api/kb/promote`（server.py:2755）。

    三条约束不能丢：
      1) 入库前必须过 plugins.nl2s.api.guard()，否则知识库可被投毒；
      2) verified=1 的模式会展示给所有人，写权限必须显式校验；
      3) db 要过 rbac.can_use_db()。
    """
    if not rbacmod.can_manage_kb(user.get("role")):
        raise Forbidden("你的角色没有知识库写权限（需要 boss/ops）")

    from orchestrator import paths as opaths
    from platform_app import qcache
    from platform_app.server import DEFAULT_DB, _find_sql_for_question
    from plugins.nl2s import api as nlapi

    question = (body.question or "").strip()
    db = (body.db or "").strip()
    sql_text = (body.sql or "").strip()
    if not sql_text:
        sql_text = _find_sql_for_question(question, db or None) or ""
    if not sql_text:
        raise AppError("找不到对应的 SQL，请先执行一次，"
                       "或把当前 SQL 一起传上来（body.sql）")
    db = db or DEFAULT_DB
    if not rbacmod.can_use_db(user.get("role"), db):
        raise Forbidden("你的角色无权在该库沉淀查询")
    try:
        sql_text, guard_err = nlapi.guard(
            sql_text, 100, db=db, extra_dbs=nlapi.extra_dbs())
    except Exception as exc:  # noqa: BLE001
        raise AppError("SQL 校验失败：%s" % exc) from exc
    if guard_err:
        raise AppError("SQL 未通过安全校验：%s" % guard_err)

    pid = deps.cache().harvest(
        question, db, sql_text, verified=True,
        creator=user.get("id") or "",
        data_version=qcache.data_version(opaths.CATALOG_DIR, db),
        scope=user.get("role") or "")
    return {"ok": True, "pattern_id": pid, "sql": sql_text}
