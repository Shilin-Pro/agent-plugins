# -*- coding: utf-8 -*-
"""测试临时目录：优先系统临时目录；退化到当前工作目录时改到仓库内 gitignored 目录。

背景（2026-11-21）：本机 tempfile.gettempdir() 偶尔退化成 cwd（进程 TMP 未设置时），
单测的 mkdtemp 于是把 `learn_brute_*`/`selftest_*` 撒在仓库根目录；测试被中断时
cleanup 不执行，残留会持续累积（实测 225 个目录、4MB+）。统一走这里即可兜底。
"""
import os
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def safe_tempdir():
    base = ""
    try:
        base = os.path.abspath(tempfile.gettempdir())
    except Exception:  # noqa: BLE001
        base = ""
    if (not base or base == ROOT
            or base.startswith(ROOT + os.sep)):
        base = os.path.join(ROOT, ".tmptests")
        os.makedirs(base, exist_ok=True)
    return base


def mkdtemp(prefix):
    """在安全临时目录下建目录（调用方负责清理）。"""
    return tempfile.mkdtemp(prefix=prefix, dir=safe_tempdir())
