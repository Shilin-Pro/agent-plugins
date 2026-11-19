# -*- coding: utf-8 -*-
"""语义层配置校验：接入新库 / 改口径 / 重新导入之后，先跑这个。

它解决的是迁移时最容易出事的一类问题：**语义配置和实际表结构漂移**。
比如客户重新导了数据，字段从 `paid_amount` 变成 `pay_amount`，语义层不会报错，
只会在运行时 1054；更糟的是枚举值没了，SQL 跑通但返回 0 行。

所以这里做三件事：
  1. 结构校验：必填键、key 唯一、维度引用存在、状态占位符可解析；
  2. 别名一致性：expr 里的 `x.col`，x 必须是声明过的别名；
  3. **与 catalog 对账**：引用的表、列必须真实存在（读 data/catalog/<db>/*.md）。

跑法：
    python -m plugins.nl2s.semantics_lint
    python -m plugins.nl2s.semantics_lint --db excel_import
    python -m plugins.nl2s.semantics_lint --file path/to.json
"""
import glob
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.dirname(os.path.dirname(_HERE))
SEM_DIR = os.environ.get("SEMANTICS_DIR") or os.path.join(_AGENT_ROOT, "data", "semantics")
CATALOG_DIR = os.environ.get("CATALOG_DIR") or os.path.join(_AGENT_ROOT, "data", "catalog")

_COL_RE = re.compile(r"^\|\s*([A-Za-z0-9_]+)\s*\|\s*[A-Za-z]", re.M)
_JOIN_RE = re.compile(r"JOIN\s+([A-Za-z0-9_]+)\s+([A-Za-z0-9_]+)", re.I)
_REF_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*)\.([A-Za-z][A-Za-z0-9_]*)\b")
_PH_RE = re.compile(r"\{status:([^{}]+)\}")


def catalog_tables(catalog_dir, db):
    """{表名: {列名}}，从 catalog 的单表 markdown 解析。"""
    out = {}
    for p in glob.glob(os.path.join(catalog_dir, db, "*.md")):
        name = os.path.basename(p)[:-3]
        try:
            text = open(p, encoding="utf-8").read()
        except OSError:
            continue
        cols = set(_COL_RE.findall(text))
        cols.discard("字段")
        out[name] = cols
    return out


def _aliases(sem, tables):
    """别名 -> 表名。来源：source.alias 和 joins 里的 JOIN x y。"""
    out = {}
    src = sem.get("source") or {}
    if src.get("table"):
        out[src.get("alias") or "t"] = src["table"]
    for sql in (sem.get("joins") or {}).values():
        for table, alias in _JOIN_RE.findall(sql or ""):
            out[alias] = table
    return out


def lint(path, catalog_dir=None):
    """返回 (errors, warnings)。errors 非空表示不能上线。"""
    errs, warns = [], []
    try:
        sem = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as e:
        return ["读不了配置 %s: %s" % (path, e)], []

    db = sem.get("db")
    if not db:
        errs.append("缺少 db 字段")
        return errs, warns

    for k in ("source", "metrics", "dimensions", "joins", "join_order"):
        if k not in sem:
            errs.append("缺少顶层字段 %s" % k)
    if errs:
        return errs, warns

    tables = catalog_tables(catalog_dir or CATALOG_DIR, db)
    if not tables:
        warns.append("找不到 catalog/%s 下的表定义，跳过表结构对账" % db)

    # ---- source
    src = sem["source"]
    stable, salias = src.get("table"), src.get("alias") or "t"
    scol = src.get("time_column")
    if tables:
        if stable not in tables:
            errs.append("source.table=%s 在 catalog 里不存在" % stable)
        elif scol and scol not in tables[stable]:
            errs.append("source.time_column=%s 不在 %s 里（现有：%s）"
                        % (scol, stable, ", ".join(sorted(tables[stable]))))

    # ---- 维度
    dims = {}
    for d in sem["dimensions"]:
        key = d.get("key")
        if not key:
            errs.append("维度缺 key：%s" % d.get("label"))
            continue
        if key in dims:
            errs.append("维度 key 重复：%s" % key)
        dims[key] = d
        if not d.get("expr"):
            errs.append("维度 %s 缺 expr" % key)
        if not d.get("values") and key != "month":
            warns.append("维度 %s 没有取值字典，只能按维度词识别、不能做过滤" % key)

    # ---- 指标
    aliases = _aliases(sem, tables)
    groups = sem.get("status_groups") or {}
    metrics = {}
    for m in sem["metrics"]:
        key = m.get("key")
        if not key:
            errs.append("指标缺 key：%s" % m.get("name"))
            continue
        if key in metrics:
            errs.append("指标 key 重复：%s" % key)
        metrics[key] = m
        for f in ("name", "expr", "base", "synonyms", "filters", "dims"):
            if f not in m:
                errs.append("指标 %s 缺少 %s" % (key, f))
        base = (m.get("base") or "").split()
        if base and tables and base[0] not in tables:
            errs.append("指标 %s 的 base=%s 在 catalog 里不存在" % (key, base[0]))
        for dk in (m.get("dims") or []):
            if dk not in dims:
                errs.append("指标 %s 引用了不存在的维度 %s" % (key, dk))
        for flt in (m.get("filters") or []):
            for g in _PH_RE.findall(flt):
                if g not in groups:
                    errs.append("指标 %s 的过滤引用了未定义的状态组 %s" % (key, g))

    # ---- 别名与列对账（expr / filters / 维度 expr）
    def check_refs(text, where):
        for alias, col in _REF_RE.findall(text or ""):
            if alias not in aliases:
                continue                      # 子查询/函数里的别名不校验
            table = aliases[alias]
            if tables and table in tables and col not in tables[table]:
                errs.append("%s 引用了 %s.%s，但 %s 没有这个字段"
                            % (where, alias, col, table))

    for d in dims.values():
        check_refs(d.get("expr"), "维度 %s" % d["key"])
    for m in metrics.values():
        check_refs(m.get("expr"), "指标 %s" % m["key"])
        for flt in (m.get("filters") or []):
            check_refs(flt, "指标 %s 的过滤" % m["key"])

    # ---- 同义词冲突：两个指标共用一个最长同义词会导致永远歧义
    seen = {}
    for m in metrics.values():
        for s in (m.get("synonyms") or []):
            seen.setdefault(s, set()).add(m["key"])
    for s, keys in seen.items():
        if len(keys) > 1:
            warns.append("同义词「%s」被多个指标使用：%s（会判为歧义）"
                         % (s, "/".join(sorted(keys))))

    return errs, warns


def main(argv):
    db = None
    path = None
    if "--db" in argv:
        db = argv[argv.index("--db") + 1]
    if "--file" in argv:
        path = argv[argv.index("--file") + 1]

    if path:
        paths = [path]
    elif db:
        paths = [os.path.join(SEM_DIR, "%s.json" % db)]
    else:
        paths = sorted(glob.glob(os.path.join(SEM_DIR, "*.json")))
        paths = [p for p in paths if not os.path.basename(p).startswith("_")]

    if not paths:
        print("没有找到语义配置（%s）" % SEM_DIR)
        return 1

    total_err = total_warn = 0
    for p in paths:
        errs, warns = lint(p)
        total_err += len(errs)
        total_warn += len(warns)
        name = os.path.basename(p)
        if not errs and not warns:
            print("[ OK ] %s" % name)
            continue
        print("[%s] %s" % ("FAIL" if errs else "WARN", name))
        for e in errs:
            print("    错误: %s" % e)
        for w in warns:
            print("    提醒: %s" % w)
    print("\n合计：%d 个错误，%d 个提醒" % (total_err, total_warn))
    return 1 if total_err else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
