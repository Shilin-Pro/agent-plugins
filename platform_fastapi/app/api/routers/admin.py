# -*- coding: utf-8 -*-
"""管理面路由：审计、统计看板、常用查询。

这组最能体现"迁移不是重写"：全部是 store 的只读查询，
换框架后应该一行业务逻辑都不变——如果这里出现了 if/else，说明分错层了。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.api import deps
from app.core.security import CurrentUser, require_page
from app.schemas.admin import SavedCreateIn

router = APIRouter(prefix="/api", tags=["管理面"])


@router.get("/audit", summary="操作审计（非 boss 只看自己）",
            dependencies=[Depends(require_page("audit"))])
def audit(user: CurrentUser, limit: int = Query(100, ge=1, le=1000)):
    viewer = None if user.get("role") == "boss" else user
    return {"audit": deps.store().list_audit(viewer_user=viewer, limit=limit)}


@router.get("/audit/writes", summary="写操作审计（成功失败都留痕）",
            dependencies=[Depends(require_page("audit"))])
def write_audit(user: CurrentUser, days: int = Query(60, ge=1, le=365)):
    return {"items": deps.store().write_audit(days)}


@router.get("/stats/summary", summary="用量总览",
            dependencies=[Depends(require_page("dashboard"))])
def stats_summary(days: int = Query(30, ge=1, le=365)):
    return deps.store().usage_summary(days)


# 这三个端点原来漏了鉴权：匿名 GET 也能读到高频问题/失败分类/意图热点。
# 旧服务是先 _require_user() 再 _allowed_page("/api/stats/")，两条都要补。
@router.get("/stats/questions", summary="高频问题",
            dependencies=[Depends(require_page("dashboard"))])
def stats_questions(days: int = Query(30, ge=1, le=365)):
    return {"items": deps.store().top_questions(days)}


@router.get("/stats/failures", summary="失败分类",
            dependencies=[Depends(require_page("dashboard"))])
def stats_failures(days: int = Query(30, ge=1, le=365)):
    return {"items": deps.store().failure_breakdown(days)}


@router.get("/stats/intents", summary="意图热点",
            dependencies=[Depends(require_page("dashboard"))])
def stats_intents(days: int = Query(30, ge=1, le=365)):
    return {"items": deps.store().intent_hotspots(days)}


@router.get("/saved", summary="常用查询列表",
            dependencies=[Depends(require_page("saved"))])
def list_saved(user: CurrentUser):
    return {"items": deps.store().list_saved_queries()}


@router.post("/saved", summary="保存常用查询",
             dependencies=[Depends(require_page("saved"))])
def create_saved(body: SavedCreateIn, user: CurrentUser):
    """对应旧 do_POST `/api/saved`：只有 saved 页面角色（boss）能写。"""
    qid = deps.store().add_saved_query(
        body.title or "未命名", body.db, body.sql, body.question,
        user.get("id") or "")
    return {"ok": True, "id": qid}


@router.delete("/saved/{qid}", summary="删除常用查询",
               dependencies=[Depends(require_page("saved"))])
def delete_saved(qid: str, user: CurrentUser):
    deps.store().delete_saved_query(qid)
    return {"ok": True}
