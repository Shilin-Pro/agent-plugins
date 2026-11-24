# -*- coding: utf-8 -*-
"""口径一致性体检：把"同一件事的手写副本"摆在一起比。

为什么要有（2026-11-24）
----------------------
“已支付”在仓库里有四份副本，值还不一样：
  semantics.status_groups 4 个 / _glossary.json 3 个 / faq_口径.md 3 个 / catalog md 2 个。
同一个问题走不同路径会得到不同数字，而且都不报错。

本模块不修，只**报**：
  1) catalog vs 真实库（缺表/缺列/枚举）—— 复用 catalog_fresh；
  2) 口径组 vs 真实库（组里有但库里没了 / 库里有但没归组）；
  3) 文本副本 vs 语义层：FAQ / 词条表里写死的 `xx_status IN (...)` 值集合，
     和语义层该列的组比对。

跑法
----
  python -m plugins.nl2s.consistency --db excel_import
  python -m plugins.nl2s.consistency --db excel_import --strict   # 有问题 exit 1
"""
import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))   # .../agent-plugins
sys.path.insert(0, ROOT)

from plugins.nl2s import catalog_fresh as fresh  # noqa: E402
from plugins.nl2s import catalog_sync as sync    # noqa: E402

_IN_LIST = re.compile(r"(\w*(?:status|state|level|type)\w*)\s+IN\s*\(([^)]*)\)", re.I)
_LIT = re.compile(r"['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]")


def _text_sources(db, catalog_dir):
    """可能写着口径副本的文本文件：词条表 + FAQ。"""
    out = []
    g = os.path.join(catalog_dir, db, "_glossary.json")
    if os.path.isfile(g):
        out.append(g)
    faq_dir = os.path.join(ROOT, "data", "faq", db)
    if os.path.isdir(faq_dir):
        for fn in sorted(os.listdir(faq_dir)):
            if fn.endswith(".md"):
                out.append(os.path.join(faq_dir, fn))
    return out


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return f.read()
    except OSError:
        return ""


def check(db, catalog_dir=None):
    """返回 [{level, where, detail}]。level = catalog / 口径 / 副本。"""
    cat_dir = sync._catalog_dir(catalog_dir)
    issues = []

    # 1) catalog vs 真实库
    res = fresh.check_db(db, cat_dir)
    if res.get("skipped"):
        issues.append({"level": "catalog", "where": db,
                       "detail": "跳过：%s" % res["skipped"]})
    else:
        for t in res["missing_tables"]:
            issues.append({"level": "catalog", "where": t, "detail": "catalog 缺表"})
        for t in res["stale_tables"]:
            issues.append({"level": "catalog", "where": t, "detail": "表已不存在"})
        for x in res["missing_columns"]:
            issues.append({"level": "catalog", "where": "%s.%s" % (x["table"], x["column"]),
                           "detail": "缺列"})
        for x in res.get("incomplete_enums") or []:
            issues.append({"level": "catalog", "where": "%s.%s" % (x["table"], x["column"]),
                           "detail": "枚举不全：%s" % ",".join(x.get("db_only_values") or [])})

    # 2) 口径组 vs 真实库
    sem = sync._load_semantics(db)
    groups, unmapped = ([], [])
    if sem:
        groups, unmapped = sync.audit_status_groups(db, sem)
        for g in groups:
            if g.get("stale"):
                issues.append({"level": "口径", "where": "组 %s" % g["group"],
                               "detail": "库里已无：%s" % ",".join(g["stale"])})
        for u in unmapped:
            issues.append({"level": "口径", "where": "%s.%s" % (u["table"], u["column"]),
                           "detail": "值没归到任何组：%s" % ",".join(u["values"])})
    else:
        issues.append({"level": "口径", "where": db, "detail": "没有语义层文件，跳过"})

    # 3) 文本副本 vs 语义层：只比"同一列的状态集合"
    if sem:
        cols = sync._group_columns(sem)
        allowed = {}
        for g, (t, c) in cols.items():
            allowed.setdefault(c, set()).update(
                str(v) for v in (sem.get("status_groups") or {}).get(g, []))
        for path in _text_sources(db, cat_dir):
            text = _read(path)
            for m in _IN_LIST.finditer(text):
                col = m.group(1)
                have = set(_LIT.findall(m.group(2)))
                want = allowed.get(col)
                if not want or not have:
                    continue
                if have != want:
                    issues.append({
                        "level": "副本",
                        "where": "%s:%s" % (os.path.basename(path), col),
                        "detail": "文本里 %s ≠ 语义层（差：%s）"
                                  % (",".join(sorted(have)),
                                     ",".join(sorted(have ^ want)))})
    return issues


def render(issues, db):
    lines = ["库 %s：共 %d 处不一致" % (db, len(issues)), ""]
    for it in issues:
        lines.append("[%s] %-28s %s" % (it["level"], it["where"], it["detail"]))
    if not issues:
        lines.append("全部一致 ✅")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="口径一致性体检（只看不改）")
    ap.add_argument("--db", action="append",
                    help="只查指定库（可多次）；不给则查 catalog 下所有库")
    ap.add_argument("--catalog-dir", default="")
    ap.add_argument("--strict", action="store_true", help="有不一致时 exit 1")
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)
    dbs = args.db or fresh.available_dbs(args.catalog_dir or None)
    if not dbs:
        print("[跳过] catalog 下没有库")
        return 0
    all_issues, by_db = [], {}
    for db in dbs:
        issues = check(db, args.catalog_dir or None)
        by_db[db] = issues
        all_issues.extend(issues)
        print(render(issues, db))
        print("")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(by_db, f, ensure_ascii=False, indent=2)
    if args.strict and all_issues:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())