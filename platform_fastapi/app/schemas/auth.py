# -*- coding: utf-8 -*-
"""请求/响应模型。只给"形状稳定"的接口建模。

判断标准：字段集合固定的（登录、分页、确认）→ 严格建模；
字段随链路变化的（handle_chat 的返回）→ 用 Envelope 透传，别硬写。
硬写的代价是 FastAPI 静默丢字段，前端报"数据没了"，且很难查。
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    """请求体基类：多余字段直接拒绝，防止前端塞 user_id 之类的越权字段。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="allow")


class LoginIn(StrictModel):
    user_id: str = Field(min_length=1, max_length=64, description="账号，不再是 user")
    password: str = Field(min_length=1, max_length=128)


class DemoLoginIn(StrictModel):
    role: str = Field(default="boss", max_length=32)
    # 旧 `_demo_login` 同时支持 role 与 user_id；迁移期不能少这一条
    user_id: str = Field(default="", max_length=64)


class PasswordIn(StrictModel):
    old_password: str = Field(default="", max_length=128)
    new_password: str = Field(min_length=6, max_length=128)
    # 前端真实载荷带 confirm（index.html:612）；旧接口也接受并做一致性校验
    confirm: str | None = Field(default=None, max_length=128)


class UserBrief(ORMModel):
    id: str
    name: str


class UserOut(ORMModel):
    id: str
    name: str
    role: str
    dept: str | None = None


class LoginOut(ORMModel):
    ok: bool = True
    user: UserOut
    perm: dict


class RoleOut(ORMModel):
    ok: bool = True
    user: UserOut
    perm: dict


class HealthOut(ORMModel):
    ok: bool = True
    plugins: list[str]
    problems: list[str]
    write_plugins: list[str]
    llm: dict
