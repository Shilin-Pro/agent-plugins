# -*- coding: utf-8 -*-
"""阶段 c：SQL 安全校验（安全红线，contract 第 9 节）。

只允许**单条 SELECT**（或 WITH ... SELECT）；禁多语句；
禁 INTO OUTFILE / INTO DUMPFILE / LOAD_FILE / LOAD DATA / SLEEP / BENCHMARK
以及一切写操作/DDL/系统库关键字；自动补 LIMIT（缺省 max_rows，上限 max_rows）。
返回 (sql, 错误码 or None)。错误码取自 contract 错误码总表：SQL_UNSAFE。

为什么还要库/表白名单（审计 P1 #4）
----------------------------------
纯黑名单挡得住 DROP，挡不住 `SELECT * FROM other_db.salary`——那是**合法的读**，
只是读错了库。实测这条能直接通过（只被补了个 LIMIT）。
所以 `FROM/JOIN` 解析出的库必须在 allowed_dbs 里；给了 allowed_tables 时
未限定库名的表也必须在白名单里。
"""
import re

DEFAULT_MAX_ROWS = 100

_FORBIDDEN = [
    (r"\bINTO\s+OUTFILE\b", "INTO OUTFILE"),
    (r"\bINTO\s+DUMPFILE\b", "INTO DUMPFILE"),
    (r"\bLOAD_FILE\b", "LOAD_FILE"),
    (r"\bLOAD\s+DATA\b", "LOAD DATA"),
    (r"\bSLEEP\s*\(", "SLEEP()"),
    (r"\bBENCHMARK\s*\(", "BENCHMARK()"),
    (r"\bUPDATE\b", "UPDATE"),
    (r"\bDELETE\b", "DELETE"),
    (r"\bINSERT\b", "INSERT"),
    (r"\bREPLACE\s+INTO\b", "REPLACE INTO"),
    (r"\bDROP\b", "DROP"),
    (r"\bALTER\b", "ALTER"),
    (r"\bTRUNCATE\b", "TRUNCATE"),
    (r"\bCREATE\b", "CREATE"),
    (r"\bRENAME\b", "RENAME"),
    (r"\bGRANT\b", "GRANT"),
    (r"\bREVOKE\b", "REVOKE"),
    (r"\bCALL\b", "CALL"),
    (r"\bEXECUTE\b", "EXECUTE"),
    (r"\bPREPARE\b", "PREPARE"),
    (r"\bHANDLER\b", "HANDLER"),
    (r"\bLOCK\s+TABLES\b", "LOCK TABLES"),
    (r"\bSET\s+@", "SET @变量"),
    (r"\bINTO\s+@", "INTO @变量"),
    (r"\bMYSQL\s*\.", "mysql 系统库"),
    (r"\bPERFORMANCE_SCHEMA\b", "performance_schema"),
    (r"\bINFORMATION_SCHEMA\b", "information_schema"),
    (r"\bSYS\s*\.", "sys 系统库"),
]

_HEAD_OK = ("SELECT", "WITH")
# 三种写法都支持：LIMIT n / LIMIT n, m（m 是行数）/ LIMIT n OFFSET k（n 是行数）
_LIMIT_RE = re.compile(
    r"\bLIMIT\s+(\d+)(?:\s*,\s*(\d+)|\s+OFFSET\s+(\d+))?\s*$", re.I)
_LIMIT_SUB_RE = re.compile(
    r"\bLIMIT\s+\d+(?:\s*,\s*\d+|\s+OFFSET\s+\d+)?\s*$", re.I)

# FROM/JOIN 后面可能是 `db`.`table` / db.table / table
_IDENT = r"(?:`([^`]+)`|([A-Za-z0-9_$\u4e00-\u9fff]+))"
_TBL_RE = re.compile(r"\b(?:FROM|JOIN)\s+" + _IDENT + r"(?:\s*\.\s*" + _IDENT + r")?",
                     re.I)
_CTE_RE = re.compile(
    r"(?:\bWITH\s+(?:RECURSIVE\s+)?|,)\s*`?([A-Za-z0-9_$]+)`?\s+AS\s*\(", re.I)



def _split_trailing_comment(sql):
    """去掉**末尾**的行注释/块注释。

    为什么：`SELECT ... -- 说明` 追加 LIMIT 后会落在注释里，等于没加；
    MySQL 仍按全量跑（审计 P2 #23）。只删尾部注释，中间的注释保留。
    """
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c in ("'", '"'):
            q = c
            i += 1
            while i < n:
                if sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == q:
                    i += 1
                    break
                i += 1
            continue
        if c == "`":
            j = sql.find("`", i + 1)
            i = n if j < 0 else j + 1
            continue
        if c == "-" and sql[i:i + 2] == "--":
            j = sql.find("\n", i)
            if j < 0:
                return sql[:i].rstrip()
            i = j + 1
            continue
        if c == "#":
            j = sql.find("\n", i)
            if j < 0:
                return sql[:i].rstrip()
            i = j + 1
            continue
        if c == "/" and sql[i:i + 2] == "/*":
            j = sql.find("*/", i + 2)
            if j < 0:
                return sql[:i].rstrip()
            i = j + 2
            continue
        i += 1
    return sql


def table_refs(sql):
    """从 FROM/JOIN 解析出 [(db or None, table), …]，已排除 CTE 名。"""
    ctes = {m.group(1).lower() for m in _CTE_RE.finditer(sql or "")}
    out = []
    for m in _TBL_RE.finditer(sql or ""):
        a = m.group(1) or m.group(2)
        b = m.group(3) or m.group(4)
        if not a:
            continue
        db = a if b else None
        tbl = b if b else a
        if tbl and tbl.lower() in ctes:
            continue
        if tbl and tbl.upper() in ("SELECT", "WHERE", "GROUP", "ORDER", "LIMIT"):
            continue
        out.append((db, tbl))
    return out


def check_scope(sql, allowed_dbs=None, allowed_tables=None):
    """库/表白名单。返回错误说明 or None。

    规则：
      - 写了库名的（db.table）：db 必须在 allowed_dbs 里；
      - 没写库名的：用连接默认库，只受 allowed_tables 约束；
      - allowed_* 为 None 表示不限（保留给自测与历史调用）。
    """
    refs = table_refs(sql)
    dbs = None
    if allowed_dbs is not None:
        dbs = {str(x).strip().lower() for x in allowed_dbs if str(x).strip()}
    tabs = None
    if allowed_tables is not None:
        tabs = {str(x).strip().lower() for x in allowed_tables if str(x).strip()}
    for db, tbl in refs:
        if db and dbs is not None and db.lower() not in dbs:
            return "SQL 访问了未授权的库：%s" % db
        if not db and tabs is not None and tbl.lower() not in tabs:
            return "SQL 访问了未授权的表：%s" % tbl
    return None


def strip_fences(text):
    """去掉模型爱加的 `sql 代码块包裹（` = 反引号）。"""
    s = (text or "").strip()
    if s.startswith("```"):
        s = s[3:]
        nl = s.find("\n")
        if nl >= 0:
            head = s[:nl].strip()
            if head == "" or head.lower() in ("sql", "mysql"):
                s = s[nl + 1:]
    s = s.rstrip()
    if s.endswith("```"):
        s = s[:-3]
    return s.strip()


def _scan(sql, literal_style):
    """扫一遍 SQL：literal_style=blank 时字面量与反引号都置空；=ident 保留标识符。"""
    out = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c in ("'", '"'):
            q = c
            i += 1
            while i < n:
                if sql[i] == "\\":
                    i += 2
                    continue
                if sql[i] == q:
                    i += 1
                    break
                i += 1
            out.append("'X'")
            continue
        if c == "`":
            j = sql.find("`", i + 1)
            if j < 0:
                break
            inner = sql[i + 1:j]
            i = j + 1
            out.append(" " if literal_style == "blank" else "`" + inner + "`")
            continue
        if c == "-" and sql[i:i + 2] == "--":
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        if c == "#":
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        if c == "/" and sql[i:i + 2] == "/*":
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _head_word(text):
    s = text.lstrip()
    while s and s[0] in "( \t\r\n`":
        s = s[1:]
    m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", s)
    return m.group(0).upper() if m else ""


def guard_sql(sql, max_rows=DEFAULT_MAX_ROWS, allowed_dbs=None,
              allowed_tables=None):
    """校验并归一化 SQL。返回 (sql, error_code or None)。"""
    try:
        max_rows = int(max_rows)
    except (TypeError, ValueError):
        max_rows = DEFAULT_MAX_ROWS
    if max_rows <= 0:
        max_rows = DEFAULT_MAX_ROWS
    max_rows = min(max_rows, 1000)

    s = strip_fences(sql)
    if not s:
        return "", "SQL_UNSAFE"

    core = s.rstrip()
    while core.endswith(";"):
        core = core[:-1].rstrip()
    if not core:
        return s, "SQL_UNSAFE"

    # 1) 多语句：去掉字面量/注释后仍有 ';' 就是多条
    probe = _scan(core, "ident")
    if ";" in probe:
        return s, "SQL_UNSAFE"

    # 2) 必须以 SELECT / WITH 开头
    if _head_word(probe) not in _HEAD_OK:
        return s, "SQL_UNSAFE"

    # 3) 关键字黑名单（字面量已置空，中文取值不会误伤）
    bare = _scan(core, "blank").upper()
    for pat, _label in _FORBIDDEN:
        if re.search(pat, bare):
            return s, "SQL_UNSAFE"

    # 3.5) 库/表白名单。用保留反引号的 ident 版本，注释已被剥掉，藏不进 FROM。
    scope_err = check_scope(probe, allowed_dbs=allowed_dbs,
                            allowed_tables=allowed_tables)
    if scope_err:
        return s, "SQL_UNSAFE"

    # 4) 补 / 收紧 LIMIT
    #    先把末尾注释去掉，否则补的 LIMIT 会落进注释里，MySQL 仍按全量跑。
    trimmed = _split_trailing_comment(core)
    if trimmed != core:
        core = trimmed
        probe = _scan(core, "ident")
    m = _LIMIT_RE.search(probe.rstrip())
    if m:
        if m.group(2) is not None:      # LIMIT offset, count —— 行数是第 2 个数
            n = int(m.group(2))
        else:                            # LIMIT n / LIMIT n OFFSET k —— 行数是第 1 个数
            n = int(m.group(1))
        if n > max_rows:
            if _LIMIT_SUB_RE.search(core.rstrip()):
                core = _LIMIT_SUB_RE.sub("LIMIT %d" % max_rows, core, count=1)
            else:
                core = core + " LIMIT %d" % max_rows
    else:
        core = core + " LIMIT %d" % max_rows

    return core, None


# ---------------------------------------------------------------- 极值收紧
_SUPERLATIVE = (("最高", "DESC"), ("最多", "DESC"), ("最大", "DESC"), ("最贵", "DESC"),
                ("最强", "DESC"), ("最低", "ASC"), ("最少", "ASC"), ("最小", "ASC"),
                ("最便宜", "ASC"))
_TOPN_RE = re.compile(r"(前|top)\s*[0-9]+", re.I)
_LIMIT_TAIL_RE = re.compile(r"\bLIMIT\s+([0-9]+)\s*$", re.I)


def tighten_superlative(question, sql):
    """问「最高的商品」只该返回 1 行，返回 20 行等于没答。

    模型经常写成 ORDER BY x DESC LIMIT 100（规则里只要求"必须带 LIMIT"）。
    这里做确定性收紧，不依赖模型听话：
      - 问题里有「前N / topN」→ 不动（那是分页列表，不是极值）
      - 有 ORDER BY 且带 LIMIT n（n>1）→ 改成 LIMIT 1
    """
    q = question or ""
    if not sql or _TOPN_RE.search(q):
        return sql
    if not any(w in q for w, _d in _SUPERLATIVE):
        return sql
    # 模型经常在末尾带分号（`… LIMIT 100;`），不剥掉就匹配不到，白改
    s = sql.strip().rstrip(";").strip()
    if not re.search(r"\bORDER\s+BY\b", s, re.I):
        return s
    m = _LIMIT_TAIL_RE.search(s)
    if not m or m.group(1) == "1":
        return s
    return s[:m.start()].rstrip() + " LIMIT 1"
