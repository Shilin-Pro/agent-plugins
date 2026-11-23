# -*- coding: utf-8 -*-
"""数据面模型：库列表 / 导入。"""
from __future__ import annotations

from pydantic import BaseModel, Field

from app.schemas.auth import StrictModel


class DbItem(BaseModel):
    """两个维度必须分开标：没授权 ≠ 没配置。"""

    name: str
    configured: bool = Field(description="语义层是否配置（决定能否指标速查）")
    queryable: bool = Field(description="查询账号能否看见（决定能否真的查）")


class DbsOut(BaseModel):
    ok: bool = True
    dbs: list[str]
    items: list[DbItem]
    default: str | None = None
    degraded: bool = Field(
        default=False,
        description="true = 查询账号看不到任何 live 库，列表可能不全")


class ImportPreviewIn(StrictModel):
    """对齐旧 `_batch_target()`：批次优先，path 作为单文件兼容入口。"""

    batch: str = Field(default="", max_length=64)
    path: str = Field(default="", max_length=500)
    db: str = Field(default="", max_length=64)
    table: str = Field(default="", max_length=64)


class ImportCommitIn(ImportPreviewIn):
    """前端真实载荷见 index.html:916。

    `ack_overwrite` 只表示"我知道同名表会被 DROP"；受保护表还要独立的
    `ack_protected`，两道确认不能合并。
    """

    expect_names: list[str] = Field(default_factory=list)
    ack_overwrite: bool = False
    ack_protected: bool = False


class ImportCommitOut(BaseModel):
    ok: bool = True
    db: str
    tables: list[str] = Field(default_factory=list)
    rules: int = 0
    chunks: int = 0
    elapsed_ms: int = 0
