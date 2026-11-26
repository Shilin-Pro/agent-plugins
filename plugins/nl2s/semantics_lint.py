# -*- coding: utf-8 -*-
"""语义层配置校验：接入新库 / 改口径 / 重新导入之后，先跑这个。

它解决的是迁移时最容易出事的一类问题：**语义配置和实际表结构漂移**。
比如客户重新导了数据，字段从 `paid_amount` 变成 `pay_amount`，语义层不会报错，
只会在运行时 1054；更糟的是枚举值没了，SQL 跑通但返回 0 行。

所以这里做三件事：
  1. 结构校验：必填键、key 唯一、维度引用存在、状态占位符可解析；
  2. 别名一致性：expr 里的 `x.col`，x 必须是声明过的别名；
  3. **与 catalog 对账**：引用的表、列必须真实存在（读 data/catalog/<db>/*.md）。

2026-11-26（P0-3a）增治理红线（V1.1 §4.3）：
  4. status 取值域 draft/approved/deprecated；缺 status 记提醒（按 draft 处理）；
  5. **approved 无 golden_sql / 无 owner 即硬阻断**（不得靠人记得补材料）；
  6. golden_sql 每条必须是单条 SELECT（禁写/危险关键字），字段 id/sql/source 齐全。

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
# 合法占位符：组名必须是小写标识符（与 metrics._resolve_filter 的正则保持一致）。
# 另用"任意花括号"正则先找所有占位符，才能把 {status:CLOSED}/{status_group:closed}
# 这些"运行期会留在 SQL 里报 1064"的拼写错误抓出来。
_PH_RE = re.compile(r"\{status:([a-z][a-z0-9_]*)\}")
_PH_ANY_RE = re.compile(r"\{[^{}]*\}")
_STR_LIT_RE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"")
# P0-3a：指标治理字段（V1.1 §4.3/§4.4）
_STATUSES = ("draft", "approved", "deprecated")
_WRITE_WORDS = {"INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE",
                "TRUNCATE", "REPLACE", "GRANT", "MERGE", "CALL",
                "OUTFILE", "LOAD_FILE"}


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


def _aliases(sem):
    """别名 -> 表名。来源：source.alias、joins 里的 JOIN x y、指标 base 里的 "表 别名"。

    指标 base 也要算进来：退款指标 base 是 "08_fact_refund r"，别名 r 只在 base
    里声明。漏掉它会把合法配置误报成"未声明的别名"。
    """
    out = {}
    src = sem.get("source") or {}
    if src.get("table"):
        out[src.get("alias") or "t"] = src["table"]
    for sql in (sem.get("joins") or {}).values():
        for table, alias in _JOIN_RE.findall(sql or ""):
            out[alias] = table
    for m in (sem.get("metrics") or []):
        parts = (m.get("base") or "").split()
        if not parts:
            continue
        table = parts[0]
        alias = parts[1] if len(parts) > 1 else None
        if alias:
            out.setdefault(alias, table)
        out.setdefault(table, table)
    return out


def _clean_expr(text):
    """剥掉字面量和反引号再找 "别名.列"，避免把 '%Y.%m' 之类误当成引用。"""
    return _STR_LIT_RE.sub("''", str(text or "")).replace("`", "")


def _check_placeholders(text, where, groups, errs):
    """status 占位符必须写成 {status:<小写组名>} 且组真实存在。

    旧实现只认 `{status:([^{}]+)}` 且直接拿组名查字典：
    `{status_group:closed}` 根本不匹配占位符正则，0 报错直接漏到运行期 1064；
    `{status:CLOSED}` 能匹配但大小写不对，报错信息也不够直白。
    """
    for raw in _PH_ANY_RE.findall(str(text or "")):
        m = _PH_RE.fullmatch(raw)
        if not m:
            errs.append("%s 里的占位符 %s 格式错误"
                        "（必须写成 {status:<小写状态组名>}）" % (where, raw))
            continue
        if m.group(1) not in groups:
            errs.append("%s 引用了未定义的状态组 %s（现有：%s）"
                        % (where, m.group(1),
                           "/".join(sorted(groups)) or "无"))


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
        for uk in (d.get("use") or []):
            if uk not in (sem.get("joins") or {}):
                errs.append("维度 %s 的 use 引用了不存在的 join 键 %s" % (key, uk))
        if not d.get("values") and key != "month":
            warns.append("维度 %s 没有取值字典，只能按维度词识别、不能做过滤" % key)

    # ---- 指标
    aliases = _aliases(sem)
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
        for uk in (m.get("use") or []):
            if uk not in (sem.get("joins") or {}):
                errs.append("指标 %s 的 use 引用了不存在的 join 键 %s" % (key, uk))
        for flt in (m.get("filters") or []):
            _check_placeholders(flt, "指标 %s 的过滤" % key, groups, errs)

    # ---- joins：引用的表/别名/字段必须真实存在（审计 P1-4：
    #      旧实现只看 JOIN 里的别名，表不存在/别名拼错都静默放过，运行期才 1146/1054）
    joins = sem.get("joins") or {}
    for jk, jsql in joins.items():
        for table, _alias in _JOIN_RE.findall(jsql or ""):
            if tables and table not in tables:
                errs.append("joins.%s 引用了 catalog 里不存在的表 %s" % (jk, table))
    for jk in (sem.get("join_order") or []):
        if jk not in joins:
            errs.append("join_order 引用了不存在的 join 键 %s" % jk)

    # ---- 别名与列对账（expr / filters / 维度 expr / join 条件）
    def check_refs(text, where):
        for alias, col in _REF_RE.findall(_clean_expr(text)):
            if alias not in aliases:
                # 旧实现这里 continue：维度 expr 里把 a.team 写成 p.team 会静默通过，
                # 运行期 SQL 直接 1054。配置里的表达式只该引用声明过的别名。
                errs.append("%s 引用了未声明的别名 %s.%s（已声明：%s）"
                            % (where, alias, col,
                               "/".join(sorted(set(aliases))) or "无"))
                continue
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
    for jk, jsql in joins.items():
        check_refs(jsql, "joins.%s" % jk)

    # ---- 治理字段（P0-3a）：status/version/owner/golden_sql（V1.1 §4.3 硬门槛）
    golden_ids = set()
    for m in metrics.values():
        key = m["key"]
        status = m.get("status")
        if status is None:
            warns.append("指标 %s 未标注 status（按 draft 处理）" % key)
        elif status not in _STATUSES:
            errs.append("指标 %s 的 status=%r 非法（允许：%s）"
                        % (key, status, "/".join(_STATUSES)))
        ver = m.get("version")
        if ver is not None and (not isinstance(ver, int) or ver < 1):
            errs.append("指标 %s 的 version 必须是 >=1 的整数，实得 %r" % (key, ver))
        goldens = m.get("golden_sql") or []
        if status == "approved":
            if not goldens:
                errs.append("指标 %s 标为 approved 但没有 golden_sql"
                            "（硬门槛：无 golden 不得 approved，V1.1 §4.3）" % key)
            if not (m.get("owner") or "").strip():
                errs.append("指标 %s 标为 approved 但缺 owner" % key)
        for g in goldens:
            gid = g.get("id") if isinstance(g, dict) else None
            where = "指标 %s 的 golden %s" % (key, gid or "?")
            if not isinstance(g, dict):
                errs.append("%s 必须是 {id,sql,source} 对象" % where)
                continue
            for gk in ("id", "sql", "source"):
                if not str(g.get(gk) or "").strip():
                    errs.append("%s 缺字段 %s" % (where, gk))
            if gid:
                if gid in golden_ids:
                    errs.append("golden id 重复：%s" % gid)
                golden_ids.add(gid)
            sql = str(g.get("sql") or "").strip()
            if not sql:
                continue
            up = sql.upper()
            if not (up.startswith("SELECT") or up.startswith("WITH")):
                errs.append("%s 不是 SELECT 开头的单条查询" % where)
            if ";" in sql.rstrip(";").strip():
                errs.append("%s 含多条语句（golden 只允许单条 SELECT）" % where)
            toks = set(re.findall(r"[A-Za-z_]+", up))
            bad = toks & _WRITE_WORDS
            if bad:
                errs.append("%s 含写/危险关键字 %s" % (where, "/".join(sorted(bad))))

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
