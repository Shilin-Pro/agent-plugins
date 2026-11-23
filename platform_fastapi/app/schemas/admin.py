# -*- coding: utf-8 -*-
"""管理面模型：常用查询。"""
from __future__ import annotations

from pydantic import Field

from app.schemas.auth import StrictModel


class SavedCreateIn(StrictModel):
    """对齐旧 do_POST `/api/saved` 的字段（title/db/sql/question）。"""

    title: str = Field(default="", max_length=120)
    db: str = Field(default="", max_length=64)
    sql: str = Field(default="", max_length=20000)
    question: str = Field(default="", max_length=500)
