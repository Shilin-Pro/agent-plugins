# -*- coding: utf-8 -*-
"""阶段 c 的补充：列名预校验。

为什么需要它：SQL 语法合法、表都在，模型却可能把 A 表的列名安到 B 表上
（实测：04_fact_order.city —— 实际 city 在 02_dim_customer，
04_fact_order 只有 receiver_city）。这类错误 MySQL 报 1054，
但原生报错信息对模型不够具体，直接拿去纠错往往救不回来。

所以在**执行之前**用手上的 catalog .md 做一次列名核对，
把「哪张表有哪列 / 这个列其实在哪张表」的精确信息喂给纠错回路。
"""
import difflib
import json
import os
import re

# 三段式 `db`.`table`.`col` 必须先归约成 table.col，否则会把 库名 当表名、
# 表名 当列名，导致 check_columns 静默失效（实测踩过：模型生成三段式时
# 列名核对全部漏检，错误 SQL 直接打到 MySQL 报 1054）。
_TRIPLE_RE = re.compile(
    r"`([A-Za-z0-9_]+)`\s*\.\s*`([A-Za-z0-9_]+)`\s*\.\s*`([A-Za-z0-9_]+)`")
# 裸写法：表名可能以数字开头（04_fact_order），中间段必须允许数字打头。
# 不能用 \b：数字前不成立，会导致第二处三段式匹配不上（实测踩过）。
_TRIPLE_BARE_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*([A-Za-z0-9_]+)\s*"
    r"\.\s*`?([A-Za-z_][A-Za-z0-9_]*)`?(?![A-Za-z0-9_])")
_IDENT_RE = re.compile(r"`([A-Za-z0-9_]+)`\s*\.\s*`([A-Za-z0-9_]+)`")
# 裸 table.column（不带反引号）。第一段允许数字开头：catalog 里的表名是
# 09_fact_review 这种，`\b[A-Za-z_]` 会把它整体漏掉（审计实测漏洞就出在这里）。
_BARE_DOT_RE = re.compile(
    r"(?<![A-Za-z0-9_.])([A-Za-z0-9_]+)\s*\.\s*`?([A-Za-z_][A-Za-z0-9_]*)`?")
_ALIAS_DOT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*`?([A-Za-z_][A-Za-z0-9_]*)`?")
_COL_DEF_RE = re.compile(r"^\|\s*([A-Za-z_][A-Za-z0-9_]*)\s*\|")
# FROM/JOIN 后面的表名，允许可选的 `db`. 前缀（模型常写 excel_import.04_fact_order）。
# `FROM (SELECT ...)` 不会匹配：括号不是标识符，子查询里的 FROM 会单独匹配到。
_FROM_RE = re.compile(
    r"\b(?:from|join)\s+(?:`?([A-Za-z0-9_]+)`?\s*\.\s*)?`?([A-Za-z0-9_]+)`?",
    re.I)
# 派生表别名 ") t" / ") AS t"。注意 `SUM(a) AS total` 也会命中，把 total 当别名——
# 这没有害处（只是多承认了一个别名），比"见到括号就整体放弃校验"精确得多。
_DERIVED_ALIAS_RE = re.compile(r"\)\s*(?:as\s+)?`?([A-Za-z_][A-Za-z0-9_]*)`?", re.I)

_SQL_WORDS = {
    "select", "from", "where", "group", "order", "by", "having", "limit",
    "join", "left", "right", "inner", "outer", "on", "as", "and", "or",
    "count", "sum", "avg", "max", "min", "round", "distinct", "case", "when",
    "then", "else", "end", "desc", "asc", "offset", "union", "with", "not",
    "null", "is", "in", "like", "between", "cast", "if", "ifnull", "coalesce",
}


def table_columns(catalog_dir, db, table):
    """从 catalog 单表 .md 里抠出字段名列表。"""
    p = os.path.join(catalog_dir, db, table + ".md")
    cols = []
    try:
        with open(p, encoding="utf-8") as f:
            for ln in f:
                m = _COL_DEF_RE.match(ln.strip())
                if m and m.group(1) != "字段":
                    cols.append(m.group(1))
    except OSError:
        return []
    return cols


def catalog_tables(catalog_dir, db):
    """这个库在 catalog 里有哪些表。优先读 _index.json，读不到退回扫 .md。

    为什么不用「扫目录里的 .md」当唯一来源：目录里还有 `00_表间关系.md`
    这种说明文件，扫出来会被当成一张表，导致"表不存在"误报。
    """
    p = os.path.join(catalog_dir, db, "_index.json")
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        names = [t.get("name") for t in (data.get("tables") or []) if t.get("name")]
        if names:
            return names
    except (OSError, ValueError):
        pass
    try:
        names = [fn[:-3] for fn in os.listdir(os.path.join(catalog_dir, db))
                 if fn.endswith(".md") and not fn.startswith("00_")]
        return sorted(names)
    except OSError:
        return []


def check_tables(sql, catalog_dir, db):
    """核对 SQL 里 FROM/JOIN 的表是否真实存在。

    为什么必须单独查一次：`check_columns` 只核对**已选中的表**的列，
    模型如果凭空写出 `04_fact_order_item`（真实表是 05_fact_order_item），
    这张表根本不在 cols_by_table 里，于是整条检查直接跳过，
    错误 SQL 一路打到 MySQL 报 1146，纠错回路拿到的提示又不含正确表名。
    实测：这是自由问数里最常见的失败，且一次纠错救不回来。

    只查 `db.table` 与裸表名；库前缀不是当前库时跳过（跨库由 guard 管）。
    """
    known = catalog_tables(catalog_dir, db)
    if not known:
        return [], ""
    known_set = set(known)
    body = _strip_literals(sql)
    problems = []
    seen = set()
    for m in _FROM_RE.finditer(body):
        pdb, tbl = m.group(1), m.group(2)
        if pdb and pdb != db:
            continue
        if tbl in known_set or tbl in seen:
            continue
        seen.add(tbl)
        close = difflib.get_close_matches(tbl, known, n=2, cutoff=0.55)
        if close:
            hint = "；相近的表是 %s" % "、".join(close)
        else:
            hint = "；这个库只有：%s" % "、".join(sorted(known)[:12])
        problems.append("表 %s 不存在%s" % (tbl, hint))
    return problems[:3], "；".join(problems[:3])


def _strip_literals(sql):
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
            out.append(" ")
            continue
        out.append(c)
        i += 1
    return "".join(out)


def reduce_triples(sql):
    """把三段式 db.tbl.col 归约成 tbl.col（反引号写法和裸写法都处理）。

    不归约会静默失效：_IDENT_RE 只能切出相邻两个标识符，遇到三段式时
    会把 库名 当表名、表名 当列名，于是「表不在清单里」直接跳过整个检查。
    实测后果：模型生成 `excel_import`.`04_fact_order`.`city` 时列名核对全放过，
    错误 SQL 打到 MySQL 才报 1054。

    注意：sub 只替换不重叠的匹配，一条 SQL 里有多个三段式时必须循环到稳定，
    否则第二处起仍是三段式（实测踩过）。

    归约结果统一成反引号形式 `tbl`.`col`：后续 _IDENT_RE 只认反引号写法，
    若保留裸写法会切不出任何 pair，检查再次静默失效（实测踩过）。
    """
    prev = None
    while prev != sql:
        prev = sql
        sql = _TRIPLE_RE.sub(
            lambda m: "`%s`.`%s`" % (m.group(2), m.group(3)), sql)
        sql = _TRIPLE_BARE_RE.sub(
            lambda m: "`%s`.`%s`" % (m.group(2), m.group(3)), sql)
    return sql


def check_columns(sql, catalog_dir, db, tables):
    """核对 SQL 里引用的列是否真实存在。

    返回 (problems: list[str], detail: str)。
    problems 为空 = 没发现问题（或 catalog 信息不足，宁可放过也不错杀）。
    detail 是给纠错回路的一句话说明。

    列来源不再只限"选中的表"（审计 P1-5）：SQL 合法地 JOIN 了真实存在、
    但没被 selector 选中的表时，旧实现既合不上该表的列，又会把它的别名
    误判成"未定义"。现在按 FROM/JOIN 里实际出现的 catalog 已知表补全列定义，
    并顺带堵上 `SELECT 09_fact_review.fake_col FROM 09_fact_review` 这种
    "选中表之外的真表 + 假列"被整体放过的漏洞。
    """
    body = reduce_triples(_strip_literals(sql))
    known_tables = catalog_tables(catalog_dir, db)
    known_set = set(known_tables)
    referenced = []
    for m in _FROM_RE.finditer(body):
        pdb, tbl = m.group(1), m.group(2)
        if pdb and pdb != db:
            continue
        if tbl in known_set and tbl not in referenced:
            referenced.append(tbl)

    cols_by_table = {}
    for t in list(tables or []) + referenced:
        if t in cols_by_table:
            continue
        cols = table_columns(catalog_dir, db, t)
        if cols:
            cols_by_table[t] = cols
    if not cols_by_table:
        return [], ""

    problems = []

    # 1) 显式 table.column：表在清单里但没有这一列 → 确定是错
    #    反引号写法与裸写法都要查：`09_fact_review`.`fake_col` 和
    #    09_fact_review.fake_col 是同一条错，但旧实现只认前者。
    seen_problems = set()
    for tbl, col in (_IDENT_RE.findall(body) + _BARE_DOT_RE.findall(body)):
        if tbl not in cols_by_table or col in cols_by_table[tbl]:
            continue
        if (tbl, col) in seen_problems:
            continue
        seen_problems.add((tbl, col))
        owners = [t for t, cs in cols_by_table.items() if col in cs]
        problems.append(
            "%s 没有 %s 列（%s 的可用列：%s）%s"
            % (tbl, col, tbl, "、".join(cols_by_table[tbl][:14]),
               ("；%s 才有 %s" % ("、".join(owners), col)) if owners else ""))

    # 2) 别名.column：别名能解析到具体表就核；解析不到时，只有在它既不是表名、
    #    也不是派生表别名的情况下才判"未定义"——宁可漏报，不要误杀正确 SQL。
    if not problems:
        alias_map = _aliases(body, cols_by_table)
        known = known_set | set(cols_by_table)
        derived = {m.group(1).lower() for m in _DERIVED_ALIAS_RE.finditer(body)}
        for al, col in _ALIAS_DOT_RE.findall(body):
            if col.lower() in _SQL_WORDS:
                continue
            tbl = alias_map.get(al)
            if tbl and col not in cols_by_table.get(tbl, ()):
                owners = [t for t, cs in cols_by_table.items() if col in cs]
                problems.append(
                    "%s（别名 %s）没有 %s 列，可用列：%s%s"
                    % (tbl, al, col, "、".join(cols_by_table[tbl][:14]),
                       ("；%s 才有 %s" % ("、".join(owners), col)) if owners else ""))
            elif not tbl and al.lower() not in derived and al not in known \
                    and al.lower() not in _SQL_WORDS:
                # 既不是表名，也没在 FROM/JOIN 或派生表里定义过 —— 一定是写错了。
                # 实测：模型写 o.product_id 但 FROM 里只有 p，MySQL 报 1054；
                # 纠错只有 1 次预算，这类错经常救不回来。
                problems.append(
                    "别名 %s 未定义（FROM/JOIN 里没有它，也不是表名）" % al)

    return problems[:4], "；".join(problems[:4])


def _aliases(body, cols_by_table):
    """解析 FROM/JOIN 里的 表名 [AS] 别名。

    先把分隔符统一成空格，避免 「表名」+空格+别名 之间夹着反引号匹配不上
    （实测踩过：只认裸表名会漏掉反引号写法，导致别名→表的映射为空，
     错误的 A 表列名被直接放过）。
    """
    amap = {}
    flat = body.replace("`", " ").lower()
    for t in cols_by_table:
        amap[t] = t
        pat = re.escape(t.lower()) + r"\s+(?:as\s+)?([a-z_][a-z0-9_]*)"
        for m in re.finditer(pat, flat):
            al = m.group(1)
            if al in _SQL_WORDS or al == "on":
                continue
            amap[al] = t
    return amap

def check_joins(sql, catalog_dir, db, tables, join_hints=None):
    """检查 JOIN 条件是否真实存在。

    为什么需要：实测模型会编造 JOIN 关系，如
        oi.order_id = c.customer_id   ← 明细表订单ID 关联 客户表客户ID
    这条 SQL **能执行、不报错**，但返回 0 行。
    用户看到空结果，以为"没有数据"，实际是 JOIN 写错了。

    这种静默错误比报错严重得多。

    返回 (problems, detail)。
    """
    body = reduce_triples(_strip_literals(sql))
    # 抠出所有 JOIN 的 ON 条件
    pairs = []
    for m in re.finditer(
            r"\bJOIN\s+`?[\w\u4e00-\u9fff]+`?(?:\s*\.\s*`?[\w\u4e00-\u9fff]+`?)?"
            r"(?:\s+(?:AS\s+)?`?([A-Za-z_][\w]*))?\s+ON\s+([^\n]+?)(?=\bJOIN\b|\bWHERE\b|"
            r"\bGROUP\b|\bORDER\b|\bLIMIT\b|$)", sql, re.I | re.S):
        on_clause = m.group(2) or ""
        for eq in on_clause.split("AND"):
            mm = re.match(r"\s*`?([\w]+)`?\s*\.\s*`?([\w]+)`?\s*=\s*`?([\w]+)`?\s*\.\s*`?([\w]+)`?",
                          eq.strip(), re.I)
            if mm:
                pairs.append((mm.group(1), mm.group(2), mm.group(3), mm.group(4)))
                continue
            mm2 = re.match(r"\s*`?([\w]+)`?\s*\.\s*`?([\w]+)`?\s*=\s*`?([\w]+)`?",
                           eq.strip(), re.I)
            if mm2:
                pairs.append((mm2.group(1), mm2.group(2), None, mm2.group(3)))

    if not pairs:
        return [], ""

    # 收集真实关系（从 catalog 的 00_表间关系.md 或 join_hints）
    real = set()
    for h in (join_hints or []):
        mm = re.search(r"([\w]+)\.([\w]+)\s*=\s*([\w]+)\.([\w]+)", h)
        if mm:
            real.add((mm.group(1), mm.group(2), mm.group(3), mm.group(4)))
            real.add((mm.group(3), mm.group(4), mm.group(1), mm.group(2)))
    # 也从 catalog 关系文件读
    import os
    rel_path = os.path.join(catalog_dir, db, "00_表间关系.md")
    try:
        with open(rel_path, encoding="utf-8") as f:
            for line in f:
                mm = re.search(r"([\w]+)\.([\w]+)\s*=\s*([\w]+)\.([\w]+)", line)
                if mm:
                    real.add((mm.group(1), mm.group(2), mm.group(3), mm.group(4)))
                    real.add((mm.group(3), mm.group(4), mm.group(1), mm.group(2)))
    except OSError:
        pass

    if not real:
        return [], ""      # 没拿到真实关系，不判断（宁可不报也不错杀）

    cols_by_table = {}
    for t in tables:
        cols_by_table[t] = table_columns(catalog_dir, db, t)
    alias_map = _build_alias_map(sql, cols_by_table)

    problems = []
    for a, ac, b, bc in pairs:
        # 判断列是否真实存在于对应表（用表名或别名反推）
        ta = _resolve_table(a, cols_by_table, alias_map)
        tb = _resolve_table(b, cols_by_table, alias_map) if b else None
        if not ta or (b and not tb):
            continue      # 别名解析不出来，放过
        if ac not in (cols_by_table.get(ta) or []) and cols_by_table.get(ta):
            continue      # 列名本身就不对，交给 check_columns
        if b and bc not in (cols_by_table.get(tb) or []) and cols_by_table.get(tb):
            continue
        # 检查是否真实关系
        hit = (ta, ac, tb, bc) in real
        if not hit and (b is None):
            # 单边写法（alias.col = value），可能是常量比较，放过
            continue
        if not hit:
            problems.append(
                "%s.%s = %s.%s 不是真实的表关系，会导致查不到数据"
                % (ta, ac, tb, bc))
    return problems[:3], "；".join(problems[:3])


def _resolve_table(name, cols_by_table, alias_map=None):
    """把表名或别名解析成表名。"""
    if name in cols_by_table:
        return name
    if alias_map and name in alias_map:
        return alias_map.get(name)
    return None


def _build_alias_map(sql, cols_by_table):
    """从 FROM/JOIN 里抠出 表名 -> 别名 的映射。

    两种写法都要认：
      FROM 04_fact_order o          (裸别名)
      FROM `db`.`04_fact_order` AS o (反引号 + AS)
    """
    amap = {}
    flat = sql.replace("`", "")
    for tname in cols_by_table:
        # 匹配 表名 后面跟的别名
        pat = re.compile(
            r"(?:FROM|JOIN)\s+(?:[\w]+\.)?" + re.escape(tname) +
            r"(?:\s+(?:AS\s+)?([A-Za-z_][A-Za-z0-9_]*))?", re.I)
        for m in pat.finditer(flat):
            alias = m.group(1)
            if alias and alias.upper() not in ("ON", "WHERE", "JOIN", "LEFT",
                                               "RIGHT", "INNER", "OUTER",
                                               "GROUP", "ORDER", "LIMIT", "AS"):
                amap[alias] = tname
            amap[tname] = tname
    return amap