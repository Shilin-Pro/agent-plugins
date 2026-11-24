# -*- coding: utf-8 -*-
"""catalog 新鲜度校验：catalog 是 e2s 生成物，但真实库会被别的系统改。

为什么必须有这一层（2026-11-22 审计 P0-new）
-------------------------------------------
`data/catalog/<db>/*.md` 由 e2s 在**导入那一刻**生成，之后不再更新。但：

  - `stock-flow` 会在导入后用 `ALTER TABLE` 把 `03_dim_product.status`
    从两态（on_sale/off_shelf）扩成三态（producing/on_sale/sold）；
  - 业务方也可能直接改库加列/加枚举值。

而 nl2s 的选表、`check_tables`/`check_columns` 全拿 catalog 当**权威白名单**。
catalog 过期 → 模型按错的枚举回答，或把真实存在的列判成"不存在"。
这比"两份口径"更危险：双源是重复，过期是**直接错**。

实测（审计记录）：catalog 写 `order_status` 只有 completed/cancelled，
真实库有 7 个值；catalog 写 `03_dim_product.status` 两态，真实库三态。

检查什么
--------
  表级：catalog 有、库里没了（DROP）        → stale
        catalog 没、库里有（新增表）          → missing
  列级：catalog 有的列、库里没了             → stale_column
        库里有的列、catalog 没写              → missing_column
  枚举：catalog 的"取值"列里出现的字面量，
        在真实列里查不到（抽样 distinct）      → stale_enum

为什么不校验所有枚举值
----------------------
`取值` 列是给人看的示意（如 `SKU-IP15-128 / SKU-M60P-256`），不是完备枚举。
只把「枚举像状态机（值少、重复率高）」的列纳入检查，避免误报刷屏；
真实值通过 `SELECT DISTINCT ... LIMIT n` 取，只读账号即可。

用法
----
  python -m plugins.nl2s.catalog_fresh                # 查所有库
  python -m plugins.nl2s.catalog_fresh --db excel_import --json out.json
  python -m plugins.nl2s.catalog_fresh --strict       # 有漂移就 exit 1（CI 用）
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s import columns as colmod  # noqa: E402

_MD_ROW = re.compile(r"^\|\s*([A-Za-z_][A-Za-z0-9_]*)\s*\|([^|]*)\|([^|]*)\|([^|]*)\|")
_VALUE_HINT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,}")
_EVAL_LIMIT = 40          # 每列最多比多少个字面量
_DISTINCT_LIMIT = 50      # 每个列取多少个真实值

# e2s 建表时固定追加的内部列（catalog 故意不写进去，不算漂移）
_INTERNAL_COLS = {"_id", "_imported_at"}

# 枚举检查只对"状态机/分类"这类低基数列有意义。
# 编码类（refund_no / coupon_code / sku_code）虽然基数也不高，但它们是**业务主键**：
# catalog 里写两三个样例只是为了示意格式，库里当然还有别的单号——
# 当成枚举不全报出来就是噪音（实测会刷 2 条无用告警）。
_ENUM_NAME = re.compile(r"(^|_)(status|state|type|level|channel|category|"
                        r"gender|is_[a-z_]+)($|_)", re.I)
_ENUM_EXCLUDE = re.compile(r"(_no|_code|_id|_sn|_number|_url|_path)$", re.I)


def _looks_enum(column):
    c = column or ""
    if _ENUM_EXCLUDE.search(c):
        return False
    return bool(_ENUM_NAME.search(c))


def _catalog_dir(explicit=None):
    if explicit:
        return explicit
    try:
        from orchestrator import paths
        return os.environ.get("CATALOG_DIR") or paths.CATALOG_DIR
    except Exception:  # noqa: BLE001
        return os.path.join(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))), "data", "catalog")


def parse_md_columns(path):
    """从单表 .md 抠 {列名: {"type":…, "values": [字面量…]}}。"""
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                m = _MD_ROW.match(ln.strip())
                if not m:
                    continue
                name, typ, _desc, vals = m.groups()
                if name == "字段":
                    continue
                out[name] = {"type": (typ or "").strip(),
                             "values": _VALUE_HINT.findall(vals or "")}
    except OSError:
        pass
    return out


def _distinct(db, table, column, limit=_DISTINCT_LIMIT):
    """真实列的去重值。失败返回 None（调用方跳过这条检查，不误报）。"""
    try:
        from plugins.nl2s import db as dbmod
        sql = ("SELECT DISTINCT `%s` AS v FROM `%s`.`%s`"
               " WHERE `%s` IS NOT NULL LIMIT %d"
               % (column, db, table, column, limit))
        rows, _cols, err = dbmod.execute(sql, db, limit)
        if err:
            return None
        return {str(r.get("v")).strip() for r in (rows or [])
                if r.get("v") is not None}
    except Exception:  # noqa: BLE001
        return None


# information_schema 一次要取全库"每表每列"一行，量级是 表数×列数。
# 以前这里写死 100、而 db.execute 又硬顶 100，导致大库被截断后**误报**
# 「表已不存在 / 列已不存在」（实测 excel_import：真实 15 表 150 列，
# 只取到 9 表 100 列，于是 10_fact_order_status_log 和 09_fact_review 的 6 列
# 全被报成"已删除"）。截断时必须明确"不知道"，绝不能当成"没有"。
_SCAN_LIMIT = 20000


def _real_tables(db):
    """真实库的表清单 + 每表列清单。连不上/取不全返回 (None, None)。

    返回 None 表示"这次没查明白"，调用方会跳过该库而不是报漂移——
    不确定 ≠ 失败，这是本模块一贯的口径。
    """
    try:
        from plugins.nl2s import db as dbmod
        trunc = {}
        # 只取 BASE TABLE：视图（v_xxx）e2s 不会写进 catalog，算成"缺表"就是噪音。
        rows, _c, err = dbmod.execute(
            "SELECT c.TABLE_NAME AS t, c.COLUMN_NAME AS c"
            " FROM information_schema.COLUMNS c"
            " JOIN information_schema.TABLES tb"
            "   ON tb.TABLE_SCHEMA = c.TABLE_SCHEMA AND tb.TABLE_NAME = c.TABLE_NAME"
            " WHERE c.TABLE_SCHEMA = '%s' AND tb.TABLE_TYPE = 'BASE TABLE'"
            " ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION"
            % db.replace("'", "''"), db, _SCAN_LIMIT, truncation=trunc)
        if err:
            return None, None
        if trunc.get("truncated"):
            # 取不全就不是全量清单，报漂移一定是假的。宁可说"查不明白"。
            return None, None
        tables = {}
        for r in (rows or []):
            name = str(r["t"])
            # 内部表不进 catalog：下划线开头（_dml_audit）与自增序列表（*_seq）。
            if name.startswith("_") or name.endswith("_seq"):
                continue
            tables.setdefault(name, set()).add(r["c"])
        return set(tables), tables
    except Exception:  # noqa: BLE001
        return None, None


def check_db(db, catalog_dir=None, max_enum_issues=30,
             real_fn=None, distinct_fn=None):
    """比对单个库。返回 dict：

      {"db", "ok", "skipped"(原因), "stale_tables":[], "missing_tables":[],
       "stale_columns":[{table,column}], "missing_columns":[...],
       "stale_enums":[{table,column,values:[库里没有的字面量]}],
       "real_table_count", "catalog_table_count"}
    """
    cat_dir = _catalog_dir(catalog_dir)
    res = {"db": db, "ok": True, "skipped": "",
           "stale_tables": [], "missing_tables": [],
           "stale_columns": [], "missing_columns": [],
           "stale_enums": [], "incomplete_enums": [],
           "real_table_count": 0, "catalog_table_count": 0}
    cat_tables = set(colmod.catalog_tables(cat_dir, db) or [])
    res["catalog_table_count"] = len(cat_tables)
    if not cat_tables:
        res["skipped"] = "catalog 里没有这个库"
        res["ok"] = False
        return res

    real, real_cols = (real_fn or _real_tables)(db)
    if real is None:
        # 两种情况都归到这里：连不上/没权限，或元数据被截断取不全。
        # 二者都不是"库里的表被删了"，所以跳过而不是报漂移。
        res["skipped"] = "连不上库、没有 information_schema 权限，或元数据未取全"
        return res          # 不确定 ≠ 失败，不误报
    res["real_table_count"] = len(real)

    res["stale_tables"] = sorted(cat_tables - real)
    res["missing_tables"] = sorted(real - cat_tables)

    for t in sorted(cat_tables & real):
        cols = parse_md_columns(os.path.join(cat_dir, db, t + ".md"))
        realset = real_cols.get(t) or set()
        cat_set = set(cols)
        for c in sorted(cat_set - realset):
            res["stale_columns"].append({"table": t, "column": c})
        for c in sorted(realset - cat_set):
            if c in _INTERNAL_COLS:
                continue          # e2s 内部列，catalog 本来就不写
            res["missing_columns"].append({"table": t, "column": c})
        # 枚举抽样：只要 catalog 里给了"取值"、且该列在真实库有值可比
        for c, info in cols.items():
            if c not in realset:
                continue
            if not _looks_enum(c):
                continue
            hinted = info["values"][:_EVAL_LIMIT]
            if not hinted:
                continue
            actual = (distinct_fn or _distinct)(db, t, c)
            if not actual:
                continue
            # 真值太少说明是自由文本（商品名等），不当枚举比
            if len(actual) > max(8, len(hinted) * 3):
                continue
            absent = [v for v in hinted if v not in actual]
            # 全部字面量都不在库里 → 更可能是"示意值"而非枚举，跳过
            if absent and len(absent) < len(hinted):
                res["stale_enums"].append(
                    {"table": t, "column": c, "values": absent[:10],
                     "db_values": sorted(actual)[:10]})
            elif absent and len(absent) == len(hinted):
                res["stale_enums"].append(
                    {"table": t, "column": c, "values": absent[:10],
                     "db_values": sorted(actual)[:10],
                     "note": "catalog 里的取值与库中完全不同"})
            # ---- 反向：catalog 写全了，但库里还有 catalog 没列的值 ----
            # 这是"枚举不全"，比"枚举错"更隐蔽：模型会以为只有 catalog 里那几种，
            # 从而拒绝回答或漏统计（实测 order_status：catalog 2 值，真实 7 值）。
            if not absent:
                extra = sorted(actual - set(hinted))
                if extra:
                    res["incomplete_enums"].append(
                        {"table": t, "column": c,
                         "catalog_values": hinted[:10],
                         "db_only_values": extra[:10]})
    if len(res["stale_enums"]) > max_enum_issues:
        res["stale_enums"] = res["stale_enums"][:max_enum_issues]

    if len(res["incomplete_enums"]) > max_enum_issues:
        res["incomplete_enums"] = res["incomplete_enums"][:max_enum_issues]
    res["ok"] = not (res["stale_tables"] or res["missing_tables"]
                     or res["stale_columns"] or res["missing_columns"]
                     or res["stale_enums"] or res["incomplete_enums"])
    return res


def available_dbs(catalog_dir=None):
    cat_dir = _catalog_dir(catalog_dir)
    try:
        names = [n for n in os.listdir(cat_dir)
                 if os.path.isdir(os.path.join(cat_dir, n))]
    except OSError:
        return []
    return sorted(n for n in names if not n.startswith(("_", ".")))


def check_all(catalog_dir=None, dbs=None):
    out = []
    for db in (dbs or available_dbs(catalog_dir)):
        out.append(check_db(db, catalog_dir))
    return out


def summary_text(results):
    lines = []
    bad = [r for r in results if not r["ok"] and not r["skipped"]]
    skipped = [r for r in results if r["skipped"]]
    for r in results:
        if r["skipped"]:
            lines.append("[ 跳过 ] %-16s %s" % (r["db"], r["skipped"]))
            continue
        tag = "OK" if r["ok"] else "漂移"
        lines.append("[%s] %-16s 表 %d/%d  stale表%d 缺表%d  stale列%d 缺列%d  枚举%d"
                     % (" OK " if r["ok"] else "漂移", r["db"],
                        r["catalog_table_count"], r["real_table_count"],
                        len(r["stale_tables"]), len(r["missing_tables"]),
                        len(r["stale_columns"]), len(r["missing_columns"]),
                        len(r["stale_enums"])))
        for t in r["stale_tables"]:
            lines.append("        · 表已不存在：%s" % t)
        for t in r["missing_tables"]:
            lines.append("        · catalog 缺表：%s" % t)
        for x in r["stale_columns"][:8]:
            lines.append("        · 列已不存在：%s.%s" % (x["table"], x["column"]))
        for x in r["missing_columns"][:8]:
            lines.append("        · catalog 缺列：%s.%s" % (x["table"], x["column"]))
        for x in (r.get("incomplete_enums") or [])[:8]:
            lines.append("        · 枚举不全：%s.%s catalog=%s 库里还有=%s"
                         % (x["table"], x["column"],
                            "/".join(x.get("catalog_values") or [])[:50],
                            "/".join(x.get("db_only_values") or [])[:60]))
        for x in r["stale_enums"][:8]:
            lines.append("        · 枚举过期：%s.%s catalog=%s 库里=%s"
                         % (x["table"], x["column"],
                            "/".join(x["values"][:5]),
                            "/".join(x.get("db_values") or [])[:60]))
    lines.append("")
    lines.append("合计：%d 个库，漂移 %d 个，跳过 %d 个"
                 % (len(results), len(bad), len(skipped)))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="catalog 新鲜度校验（catalog vs 真实库）")
    ap.add_argument("--db", action="append", help="只查指定库（可多次）")
    ap.add_argument("--catalog-dir", default="", help="catalog 根目录")
    ap.add_argument("--json", default="", help="结果写到文件")
    ap.add_argument("--strict", action="store_true", help="有漂移则 exit 1")
    args = ap.parse_args(argv)

    results = check_all(args.catalog_dir or None, args.db)
    print(summary_text(results))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"checked_at": __import__("time").time(),
                       "results": results}, f, ensure_ascii=False, indent=2)
        print("报告：%s" % args.json)
    if args.strict and any(not r["ok"] and not r["skipped"] for r in results):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
