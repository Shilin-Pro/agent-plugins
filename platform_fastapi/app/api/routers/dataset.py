# -*- coding: utf-8 -*-
"""数据面路由：库列表、Excel 导入。

导入是项目里唯一"客户端直接上传原始字节"的接口，旧前端用的是
`application/octet-stream` + `?name=&batch=`（index.html:837）。
新实现同时支持两种线格式：

- 旧：裸 body（不改前端即可迁移）；
- 新：multipart/form-data（更适合浏览器与大文件）。

预检/提交仍复用旧 Handler 的实现（legacy_bridge），行为与旧服务同源；
等 `_import_*` 抽成纯函数后，再删 bridge。
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Request

from app.api import deps
from app.core.errors import AppError
from app.core.jsonx import json_response
from app.core.security import CurrentUser, require_page
from app.schemas.dataset import DbsOut, ImportCommitIn, ImportPreviewIn
from app.services import legacy_bridge

router = APIRouter(prefix="/api", tags=["数据面"])


@router.get("/dbs", response_model=DbsOut, summary="可用库与权限")
def list_dbs(user: CurrentUser):
    from platform_app.server import _dbs_payload    # 权限裁剪逻辑留在原处
    return _dbs_payload(user.get("role"))


def _batch_files(dirpath: str) -> list[str]:
    from platform_app.server import IMPORT_EXTS
    try:
        return sorted(n for n in os.listdir(dirpath)
                      if os.path.splitext(n)[1].lower() in IMPORT_EXTS)
    except OSError:
        return []


@router.post("/import/upload", summary="上传表格（裸 body / multipart 双兼容）")
async def import_upload(request: Request,
                        user: dict = Depends(require_page("import"))):
    """先落盘再预检：与旧实现一致（上传只写文件，不碰数据库）。

    旧实现把整个文件读进内存再判上限；这里边收边写，超限立刻中断，
    150MB 的 Excel 不会把进程内存打满。批次文件数/总大小也在这里挡，
    否则一个批次可以无限塞文件（旧 `_import_upload` 有这两道，迁移时丢了）。
    """
    from platform_app.server import (MAX_BATCH_BYTES, MAX_BATCH_FILES,
                                     MAX_UPLOAD_BYTES, batch_dir, new_batch_id,
                                     rel_upload, safe_upload_name,
                                     unique_file_path)

    ctype = (request.headers.get("content-type") or "").lower()
    up = None
    if ctype.startswith("multipart/form-data"):
        form = await request.form()
        up = form.get("file")
        raw_name = getattr(up, "filename", "") or ""
        batch = str(form.get("batch") or request.query_params.get("batch") or "").strip()
    else:
        # 旧前端：POST /api/import/upload?name=x.xlsx&batch=... + 裸字节
        raw_name = request.query_params.get("name") or ""
        batch = (request.query_params.get("batch") or "").strip()

    try:
        name = safe_upload_name(raw_name)
    except ValueError as exc:
        raise AppError(str(exc)) from exc

    try:
        batch_id = batch or new_batch_id()
        d = batch_dir(batch_id, create=True)
    except ValueError as exc:
        raise AppError(str(exc)) from exc

    existing = _batch_files(d)
    if len(existing) >= MAX_BATCH_FILES:
        raise AppError(
            "一次最多导入 %d 个文件（当前批次已有 %d 个）"
            % (MAX_BATCH_FILES, len(existing)))
    total = sum(os.path.getsize(os.path.join(d, n)) for n in existing)
    if total >= MAX_BATCH_BYTES:
        raise AppError(
            "批次总大小超过 %.0f MB"
            % (MAX_BATCH_BYTES / 1024.0 / 1024.0), status=413)

    target = unique_file_path(d, name)
    written = 0
    try:
        with open(target, "wb") as fh:
            if up is not None:
                while True:
                    chunk = await up.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_UPLOAD_BYTES or total + written > MAX_BATCH_BYTES:
                        raise AppError(
                            "文件过大（单文件上限 %.0f MB，批次上限 %.0f MB）"
                            % (MAX_UPLOAD_BYTES / 1024.0 / 1024.0,
                               MAX_BATCH_BYTES / 1024.0 / 1024.0), status=413)
                    fh.write(chunk)
            else:
                # Content-Length 只是预判；真正的上限按实际写入字节算
                cl = (request.headers.get("content-length") or "").strip()
                if cl.isdigit() and int(cl) > MAX_UPLOAD_BYTES:
                    raise AppError(
                        "文件过大（上限 %.0f MB）"
                        % (MAX_UPLOAD_BYTES / 1024.0 / 1024.0), status=413)
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    written += len(chunk)
                    if written > MAX_UPLOAD_BYTES or total + written > MAX_BATCH_BYTES:
                        raise AppError(
                            "文件过大（单文件上限 %.0f MB，批次上限 %.0f MB）"
                            % (MAX_UPLOAD_BYTES / 1024.0 / 1024.0,
                               MAX_BATCH_BYTES / 1024.0 / 1024.0), status=413)
                    fh.write(chunk)
        if written == 0:
            raise AppError("文件为空")
    except Exception:
        # 半截文件不留在批次目录，否则下一次预检会把坏文件算进去
        try:
            if os.path.exists(target):
                os.unlink(target)
        except OSError:
            pass
        raise

    return {"ok": True, "batch": batch_id, "name": name,
            "path": rel_upload(target), "bytes": written,
            "total_bytes": total + written}


@router.post("/import/preview", summary="导入预检（只读，不写库）")
def import_preview(body: ImportPreviewIn,
                   user: dict = Depends(require_page("import"))):
    payload, status, _headers = legacy_bridge.call(
        "_import_preview", body.model_dump(), user)
    return json_response(payload, status)


@router.post("/import/commit", summary="确认导入（写库，需二次确认）")
def import_commit(body: ImportCommitIn,
                  user: dict = Depends(require_page("import"))):
    # `_import_commit` 内含"同名表 409 二次确认"和"受保护表独立确认"两道闸，
    # 不能在这里重写一遍；bridge 保证与旧服务同一实现。
    payload, status, _headers = legacy_bridge.call(
        "_import_commit", body.model_dump(), user)
    return json_response(payload, status)
