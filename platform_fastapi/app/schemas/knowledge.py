# -*- coding: utf-8 -*-
"""知识面模型：沉淀 / 知识卡。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.auth import StrictModel


class PatternOut(BaseModel):
    """只加不减：旧接口会把 scope/created_at 一起返回，迁移期别裁掉。"""

    model_config = ConfigDict(extra="allow")

    id: int | str
    question: str
    db: str | None = None
    sql_text: str
    tables: str | None = None
    hit_count: int = 0
    success_count: int = 0
    fail_count: int = 0
    verified: int = 0
    stale: int = 0
    last_used: float | None = None
    sql_fp: str | None = None
    scope: str | None = None
    created_at: float | None = None


class PatternListOut(BaseModel):
    """旧线格式：`{"items": [...], "db": ...}`（index.html:1472）。"""

    model_config = ConfigDict(extra="allow")

    items: list[PatternOut] = Field(default_factory=list)
    db: str | None = None


class PromoteIn(StrictModel):
    question: str = Field(min_length=1, max_length=500)
    db: str = Field(default="", max_length=64)
    sql: str = Field(default="", max_length=20000)


class LearningApproveIn(StrictModel):
    """与旧接口对齐：前端发 `{card_id, decision}`（index.html:1049）。"""

    card_id: int = Field(ge=1)
    decision: Literal["approve", "reject"]


class LearningRollbackIn(StrictModel):
    """回退知识沉淀：batch_id 整批退，或 log_id 单条退（至少一个）。

    仅运维/脚本使用；撤销一次审批请用 LearningWithdrawIn。
    """

    batch_id: str | None = Field(default=None, max_length=64)
    log_id: int | None = Field(default=None, ge=1)


class LearningWithdrawIn(StrictModel):
    """撤回已审批的知识卡（删向量块 + 失效相关沉淀）。"""

    card_id: int = Field(ge=1)
    reason: str = Field(default="", max_length=200)


class KnowledgeRebuildIn(StrictModel):
    db: str = Field(min_length=1, max_length=64)


class KnowledgeStats(BaseModel):
    db: str
    docs: int = 0
    chunks: int = 0
    embedded: int = 0
    updated_at: float | None = None
