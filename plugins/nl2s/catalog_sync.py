# -*- coding: utf-8 -*-
"""catalog 自愈：把真实库的结构同步回 catalog，并把漂移修掉。

为什么要有这一层
----------------
`catalog_fresh` 只**报告**漂移（缺表/缺列/枚举不全），不修。于是：
  - 库里后建的表（stock-flow、状态日志）永远进不了 catalog，模型看不见；
  - 枚举值只停留在导入那一刻，真实库多了 5 个状态也没人写回去。

本模块在 `catalog_fresh` 的 diff 之上加"修复"那一半。默认 **dry-run**，
只输出计划；`--apply` 才落盘，且先备份整个 `catalog/<db>/`。

能自动修的（事实层，可从库推出）
--------------------------------
  gen_tables   缺表 → 用 e2s 的 generate() 只重生成这几张（不碰数据、不 DROP）
  fix_enums    枚举不全/过期 → 只重写 .md 那一行「取值」单元格，
               整表说明一个字都不动（避免把人工措辞冲掉、避免调 LLM）
  prune_index  表已被删 → 从 _index.json 摘掉（md 保留，可回滚）

只报告、不自动修的
------------------
  列级漂移     表加列/删列 → 重生成整表会冲掉说明，先让人确认
  口径组       库里新出现的状态归哪个组 = 业务决策，不是数据事实
               （--prune-status-groups 只删"库里已不存在的值"，永不新增）

为什么不调 LLM
--------------
补一张表结构需要中文说明，但"版本一"先用 e2s 的规则兜底（use_llm=False）：
快速、可重复、不会因为模型抽风改掉别的表的措辞。需要更好的说明时用 --llm。

用法
----
  python -m plugins.nl2s.catalog_sync --db excel_import            # 只报告
  python -m plugins.nl2s.catalog_sync --db excel_import --apply    # 落盘
  python -m plugins.nl2s.catalog_sync --db excel_import --apply --llm
  python -m plugins.nl2s.catalog_sync --db excel_import --json plan.json
"""
import argparse
import json
import os
import re
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s import catalog_fresh as fresh  # noqa: E402

INTERNAL_TABLES = ("_dml_audit", "product_id_seq")


# ---------------------------------------------------------------- 路径 / IO
def _catalog_dir(explicit=None):
    return fresh._catalog_dir(explicit)


def _semantics_path(db):
    try:
        from plugins.e2s import _paths
        root = os.path.join(_paths.DEFAULT_DATA_DIR, "semantics")
    except Exception:  # noqa: BLE001
        root = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "data", "semantics")
    return os.path.join(root, db + ".json")


def _load_semantics(db):
    try:
        with open(_semantics_path(db), encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def _backup(catalog_dir, db):
    """整库备份到 catalog/_backup/<db>_<ts>/（_ 开头，available_dbs 不会当成库）。"""
    src = os.path.join(catalog_dir, db)
    if not os.path.isdir(src):
        return ""
    dst = os.path.join(catalog_dir, "_backup",
                       "%s_%s" % (db, time.strftime("%Y%m%d%H%M%S")))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copytree(src, dst)
    return dst


# ---------------------------------------------------------------- 口径审计
def _alias_tables(sem):
    """别名 → 表名：source + joins 里解析。"""
    out = {}
    src = (sem or {}).get("source") or {}
    if src.get("table"):
        out[str(src.get("alias") or "t")] = str(src["table"])
    for jsql in ((sem or {}).get("joins") or {}).values():
        mm = re.search(r"JOIN\s+(\w+)\s+(\w+)\s+ON", str(jsql), re.I)
        if mm:
            out[mm.group(2)] = mm.group(1)
    return out


def _dim_columns(sem):
    """维度 → (表, 列, 取值)：维度 expr 形如 o.order_status。"""
    alias = _alias_tables(sem)
    out = []
    for d in (sem or {}).get("dimensions") or []:
        expr = str((d or {}).get("expr") or "")
        mm = re.match(r"\s*(\w+)\.(\w+)\s*$", expr)
        if not mm:
            continue
        table = alias.get(mm.group(1))
        if table:
            out.append({"table": table, "column": mm.group(2),
                        "values": [str(v) for v in (d.get("values") or [])]})
    return out


def _group_columns(sem):
    """组名 → (表, 列)。

    两级反推，和红线用的是同一个思路：
      1. 首选 metrics[].filters 里的 `{status:<组>}` 占位符（最可靠）；
      2. 兜底看维度的取值和这个组重叠多少（只有 paid/refund_done 会出现在指标里，
         cancelled/pending 这类只给红线用的组得靠第 2 级）。
    """
    out = {}
    for m in (sem or {}).get("metrics") or []:
        if not isinstance(m, dict):
            continue
        base = (m.get("base") or "").split()
        table = base[0] if base else ""
        for flt in (m.get("filters") or []):
            mm = re.search(r"(\w+)\.(\w+)\s+IN\s+\{status:([a-z0-9_]+)\}",
                           str(flt), re.I)
            if mm:
                out.setdefault(mm.group(3), (table, mm.group(2)))
    dims = _dim_columns(sem)
    for g, vals in ((sem or {}).get("status_groups") or {}).items():
        if g in out:
            continue
        best, best_n = None, 0
        for d in dims:
            n = len(set(str(v) for v in vals) & set(d["values"]))
            if n > best_n:
                best, best_n = d, n
        if best:
            out[g] = (best["table"], best["column"])
    return out


def audit_status_groups(db, sem):
    """口径组 vs 真实库。

    返回 (groups, unmapped)：
      groups   [{group, table, column, stale, note}]
               stale = 组里有、库里已经没有（可安全删除，不影响任何计算）
      unmapped [{table, column, values}]
               库里有的值、任何组都没收 —— 需要人决定归哪组，绝不自动加

    "未归组" 要按整个库算，不能按单个组算：cancelled/closed 不在 paid 组里是
    正常的，它们在 cancelled 组里。按组算会把正常的排除关系误报成缺失。
    """
    defs = (sem or {}).get("status_groups") or {}
    cols = _group_columns(sem)
    cache = {}

    def actual_of(table, column):
        key = (table, column)
        if key not in cache:
            cache[key] = fresh._distinct(db, table, column) or set()
        return cache[key]

    groups, covered = [], {}
    for g, vals in defs.items():
        tc = cols.get(g)
        if not tc:
            groups.append({"group": g, "table": "", "column": "",
                           "stale": [], "note": "反推不到列名，跳过"})
            continue
        table, column = tc
        vals = [str(v) for v in vals]
        actual = actual_of(table, column)
        if not actual:
            groups.append({"group": g, "table": table, "column": column,
                           "stale": [], "note": "取不到真实值，跳过"})
        else:
            groups.append({"group": g, "table": table, "column": column,
                           "stale": [v for v in vals if v not in actual]})
        covered.setdefault((table, column), set()).update(vals)

    unmapped = []
    for (table, column), have in covered.items():
        extra = sorted(actual_of(table, column) - have)
        if extra:
            unmapped.append({"table": table, "column": column, "values": extra})
    return groups, unmapped


# ---------------------------------------------------------------- 生成计划
def _view_tables(db):
    """库里的视图名。e2s 的 collect() 只处理 BASE TABLE，视图进不了 catalog。"""
    try:
        from plugins.nl2s import db as dbmod
        sql = ("SELECT TABLE_NAME AS t FROM information_schema.TABLES"
               " WHERE TABLE_SCHEMA = '%s' AND TABLE_TYPE = 'VIEW'" % db.replace("'", "''"))
        rows, _c, err = dbmod.execute(sql, db, 1000)
        if err:
            return set()
        return {str(r["t"]) for r in (rows or [])}
    except Exception:  # noqa: BLE001
        return set()
def plan(db, catalog_dir=None):
    """算「要改什么」，不写任何文件。"""
    cat_dir = _catalog_dir(catalog_dir)
    check = fresh.check_db(db, cat_dir)
    sem = _load_semantics(db)
    p = {"db": db, "catalog_dir": cat_dir, "check": check,
         "actions": [], "notes": [], "status_groups": [], "unmapped": [],
         "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    if check.get("skipped"):
        p["notes"].append("跳过：%s" % check["skipped"])
        return p

    views = _view_tables(db)
    missing, skipped_t = [], []
    for t in check["missing_tables"]:
        if t in INTERNAL_TABLES:
            skipped_t.append("%s（内部表）" % t)
        elif t in views:
            skipped_t.append("%s（视图）" % t)
        else:
            missing.append(t)
    if missing:
        p["actions"].append({"kind": "gen_tables", "tables": missing,
                             "why": "catalog 缺表，模型完全看不见"})
    if skipped_t:
        p["notes"].append("不进 catalog（e2s 只处理 BASE TABLE）：%s"
                          % "、".join(skipped_t))

    enum_items = (check.get("incomplete_enums") or []) + (check.get("stale_enums") or [])
    if enum_items:
        p["actions"].append({"kind": "fix_enums", "items": enum_items,
                             "why": "只重写「取值」单元格"})

    if check["stale_tables"]:
        p["actions"].append({"kind": "prune_index",
                             "tables": list(check["stale_tables"]),
                             "why": "表已不存在，从索引摘掉（md 保留）"})

    if check["missing_columns"] or check["stale_columns"]:
        p["notes"].append(
            "列级漂移只报告不自动改（重生成整表会冲掉说明）：缺列 %d、删列 %d"
            % (len(check["missing_columns"]), len(check["stale_columns"])))

    if sem:
        p["status_groups"], p["unmapped"] = audit_status_groups(db, sem)
    else:
        p["notes"].append("没有语义层文件（%s），跳过口径审计" % _semantics_path(db))
    return p


# ---------------------------------------------------------------- 渲染
def render(p):
    c = p["check"]
    lines = []
    lines.append("库 %s   catalog=%s" % (p["db"], p["catalog_dir"]))
    lines.append("表 %d/%d   缺表 %d   删表 %d   缺列 %d   删列 %d   枚举漂移 %d"
                 % (c["catalog_table_count"], c["real_table_count"],
                    len(c["missing_tables"]), len(c["stale_tables"]),
                    len(c["missing_columns"]), len(c["stale_columns"]),
                    len(c.get("incomplete_enums") or []) + len(c.get("stale_enums") or [])))
    lines.append("")
    if not p["actions"]:
        lines.append("没有需要修复的动作。")
    for a in p["actions"]:
        if a["kind"] == "gen_tables":
            lines.append("[缺表] %s" % ", ".join(a["tables"]))
            lines.append("       → 将生成 md + 写入 _index（%d 张，说明走规则兜底）"
                         % len(a["tables"]))
        elif a["kind"] == "fix_enums":
            for x in a["items"]:
                if "db_only_values" in x:
                    lines.append("[枚举不全] %s.%s  catalog=%s  →  库里还有 %s"
                                 % (x["table"], x["column"],
                                    "/".join(x.get("catalog_values") or [])[:40],
                                    "/".join(x.get("db_only_values") or [])[:50]))
                else:
                    lines.append("[枚举过期] %s.%s  catalog=%s  →  库里=%s"
                                 % (x["table"], x["column"],
                                    "/".join(x.get("values") or [])[:40],
                                    "/".join(x.get("db_values") or [])[:50]))
            lines.append("       → 只改这 %d 个单元格，其余字节不动" % len(a["items"]))
        elif a["kind"] == "prune_index":
            lines.append("[删表] %s" % ", ".join(a["tables"]))
            lines.append("       → 从 _index.json 摘掉，md 文件保留")
    for g in p["status_groups"]:
        if g.get("note"):
            lines.append("[口径] %s（%s.%s）：%s"
                         % (g["group"], g.get("table") or "-",
                            g.get("column") or "-", g["note"]))
            continue
        if g["stale"]:
            lines.append("[口径] %s（%s.%s）：库里已无 %s  ← --prune-status-groups 可删"
                         % (g["group"], g["table"], g["column"],
                            ",".join(g["stale"])))
    for u in p.get("unmapped") or []:
        lines.append("[未归组] %s.%s = %s"
                     % (u["table"], u["column"], ",".join(u["values"])))
    if p.get("unmapped"):
        lines.append("")
        lines.append("注意：上面这些值不在任何口径组里。归哪组是业务决策，")
        lines.append("      本工具不会替你加（--prune-status-groups 只删不加）。")
    for n in p["notes"]:
        lines.append("[注意] %s" % n)
    lines.append("")
    lines.append("dry-run，未写入任何文件。" if not p.get("applied")
                 else "已写入。")
    return "\n".join(lines)


# ---------------------------------------------------------------- 执行
_SEP = re.compile(r"^\|")


def _cell_sep(prev):
    """沿用原来的分隔符：作者用「、」就继续用「、」。"""
    return "、" if "、" in (prev or "") else " / "


def _rewrite_enum_cell(path, column, actual):
    """只重写 md 里某一行的「取值」单元格。返回 (ok, before, after)。"""
    if not os.path.isfile(path):
        return False, "", ""
    with open(path, encoding="utf-8") as f:
        lines = f.read().split("\n")
    before = after = ""
    for i, ln in enumerate(lines):
        if not ln.startswith("|"):
            continue
        parts = ln.split("|")
        if len(parts) < 6 or parts[1].strip() != column:
            continue
        prev = parts[4].strip()
        before = prev
        old_vals = [v for v in re.split(r"[、/,，\s]+", prev) if v]
        # 保留作者原有顺序，把库里新增的值按字母序追加在后面
        vals = [v for v in old_vals if v in actual]
        vals += sorted(v for v in actual if v not in old_vals)
        if not vals:
            return False, prev, prev
        sep = _cell_sep(prev)
        cell = sep.join(vals)
        if len(cell) > 300:                     # 超长就截断，和 prompt 预算同向
            cell = cell[:300] + "…"
        if cell == prev:
            return False, prev, prev
        parts[4] = " " + cell + " "
        lines[i] = "|".join(parts)
        after = cell
        break
    if not after:
        return False, before, after
    _atomic_write(path, "\n".join(lines))
    return True, before, after


def _regen_tables(db, cat_dir, tables, use_llm=False):
    """用 e2s 的生成器只重生成指定的表（不碰数据、不 DROP 表）。"""
    from plugins.e2s import _paths as epaths
    from plugins.e2s import catalog as cat
    core = epaths.load_core()
    engine = core.make_engine(None)
    # 2026-11-24：e2s 的 generate() 已改成"读旧规则 → 校验 → 合并"，
    # 不再整份覆盖 _rules.json，所以这里不需要再做"存-还原"补丁了。
    try:
        info = cat.generate(core, db, cat_dir, tables=list(tables),
                            use_llm=use_llm, engine=engine,
                            semantics=_load_semantics(db))
    finally:
        try:
            engine.dispose()
        except Exception:                        # noqa: BLE001
            pass
    return info


def apply_plan(p, use_llm=False, embed=False, prune_status=False, store=True):
    """执行计划。返回写入了什么（便于审计与回滚判断）。"""
    cat_dir, db = p["catalog_dir"], p["db"]
    out = {"backup": "", "gen_tables": [], "fix_enums": [],
           "prune_index": [], "status_pruned": [], "index_touched": False}
    if not p["actions"] and not p["status_groups"]:
        p["applied"] = True
        return out
    out["backup"] = _backup(cat_dir, db)

    for a in p["actions"]:
        if a["kind"] == "gen_tables":
            info = _regen_tables(db, cat_dir, a["tables"], use_llm=use_llm)
            out["gen_tables"] = list(a["tables"])
            # 只把这几张表的块写进向量库；用 upsert 不用 replace_db，
            # 否则会删掉其它表的知识块。
            chunks = [c for c in (info.get("chunks") or [])
                      if c.get("kind") != "table"
                      or c.get("table_name") in set(a["tables"])]
            if store:
                try:
                    from pluginlib.schema_store import SchemaStore
                    st = SchemaStore()
                    try:
                        st.upsert(db, chunks, do_embed=embed)
                    finally:
                        st.close()
                except Exception as e:           # noqa: BLE001
                    p["notes"].append("向量库更新失败（不影响 catalog）：%s" % e)

        elif a["kind"] == "fix_enums":
            for x in a["items"]:
                actual = fresh._distinct(db, x["table"], x["column"]) or set()
                if not actual:
                    continue
                md = os.path.join(cat_dir, db, x["table"] + ".md")
                ok, before, after = _rewrite_enum_cell(md, x["column"], actual)
                if ok:
                    out["fix_enums"].append({"table": x["table"],
                                             "column": x["column"],
                                             "before": before[:80],
                                             "after": after[:80]})

        elif a["kind"] == "prune_index":
            out["prune_index"] = list(a["tables"])

    # 口径组：只删「库里已经不存在的值」，永不新增
    if prune_status:
        sem = _load_semantics(db)
        if sem and (out["status_pruned"] or True):
            groups = sem.get("status_groups") or {}
            changed = False
            for g in p["status_groups"]:
                if g.get("stale") and g["group"] in groups:
                    keep = [v for v in groups[g["group"]] if v not in g["stale"]]
                    if keep and keep != groups[g["group"]]:
                        groups[g["group"]] = keep
                        out["status_pruned"].append({"group": g["group"],
                                                     "removed": list(g["stale"])})
                        changed = True
            if changed:
                _atomic_write(_semantics_path(db),
                              json.dumps(sem, ensure_ascii=False, indent=2) + "\n")

    # 重写 _index.json：a) 摘掉已删的表；b) 让平台的 SQL 缓存失效
    # （平台拿 _index.json 的 mtime+size 当版本号，见 platform_app/qcache.py）
    idx_path = os.path.join(cat_dir, db, "_index.json")
    if os.path.isfile(idx_path):
        try:
            with open(idx_path, encoding="utf-8") as f:
                idx = json.load(f)
            drop = set(out["prune_index"])
            if drop:
                idx["tables"] = [t for t in (idx.get("tables") or [])
                                 if t.get("name") not in drop]
            idx["synced_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _atomic_write(idx_path, json.dumps(idx, ensure_ascii=False, indent=2) + "\n")
            out["index_touched"] = True
        except (OSError, ValueError) as e:
            p["notes"].append("_index.json 重写失败：%s" % e)

    p["applied"] = True
    return out


# ---------------------------------------------------------------- CLI
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="catalog 自愈：把真实库结构同步回 catalog（默认 dry-run）")
    ap.add_argument("--db", required=True, help="库名")
    ap.add_argument("--catalog-dir", default="")
    ap.add_argument("--apply", action="store_true", help="真正落盘（默认只报告）")
    ap.add_argument("--llm", action="store_true",
                    help="补表时调 LLM 写中文说明（默认用规则兜底）")
    ap.add_argument("--embed", action="store_true",
                    help="写向量库时调用 embedding（默认只存文本）")
    ap.add_argument("--prune-status-groups", action="store_true",
                    help="删掉口径组里「库里已不存在的值」（只删不加）")
    ap.add_argument("--no-store", action="store_true",
                    help="不写向量库（只修 catalog 文件，验证用）")
    ap.add_argument("--json", default="", help="计划写到文件")
    args = ap.parse_args(argv)

    p = plan(args.db, args.catalog_dir or None)
    if args.apply:
        try:
            p["wrote"] = apply_plan(p, use_llm=args.llm, embed=args.embed,
                                    prune_status=args.prune_status_groups,
                                    store=not args.no_store)
        except Exception as e:                   # noqa: BLE001
            print("执行失败：%s: %s" % (type(e).__name__, e))
            return 3
    print(render(p))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(p, f, ensure_ascii=False, indent=2, default=str)
        print("\n计划：%s" % args.json)
    if args.apply:
        wrote = p.get("wrote") or {}
        print("\n备份：%s" % (wrote.get("backup") or "无"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
