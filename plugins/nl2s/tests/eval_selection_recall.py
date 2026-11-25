# -*- coding: utf-8 -*-
"""选表召回评测：拿平台缓存里的**真实问法**当题集，量 BM25 选表够不够。

为什么用 query_pattern 当题集
------------------------------
手写题集只有十几条，而且是自己写的，天然偏向 BM25 能过的那种问法（14 题能到 92.9%）。
平台缓存表 query_pattern 里存的是真实问过的问题 + 当时用的 SQL，
「SQL 里 FROM/JOIN 的表」就是免费的 ground truth，零标注成本。

注意：ground truth 来自当时生成的 SQL，SQL 本身错了评测也会跟着错；
样本里混了测试问法。它是"回归看板"，不是"绝对准确率"。

跑法
----
  python -m plugins.nl2s.tests.eval_selection_recall
  python -m plugins.nl2s.tests.eval_selection_recall --db excel_import --strict
  python -m plugins.nl2s.tests.eval_selection_recall --supplement   # 额外测 RAG 补表通道

默认不跑补表：2026-11-24 起生产链路已不接补表（依 docs/RAG补表-取舍评估-20261124.md），
回归要与生产对齐；`--supplement` 只用于单独评估那条已下线通道。

退出码：0 正常（或库不存在跳过）；--strict 且 Top3 低于阈值时 1。
"""
import argparse
import json
import os
import re
import sqlite3
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))          # .../plugins/nl2s/tests
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))  # .../agent-plugins
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(ROOT))))

from plugins.nl2s import selector as S  # noqa: E402

_TBL = re.compile(r"(?:FROM|JOIN)\s+(?:\w+\.)?(\d{2}_\w+)", re.I)
# CTE 名：`WITH RECURSIVE cat_tree AS (...)` 里的 cat_tree 是临时结果集，
# 不是物理表。旧的 tables 字段抽取把它混进 GT，会让"答案表给全没"永远为假。
_CTE = re.compile(r"(?:\bWITH\b\s+(?:RECURSIVE\s+)?|\bUNION\s+ALL.*?)"
                  r"(\w+)\s+AS\s*\(", re.I)

# 2026-11-24：评测输入错配修正。
#
# query_pattern.question 存的是**用户原话**，但线上 nl2s 拿到的不是原话：
# 决策 LLM 会借 history/context_hint 把省略句补全成完整问句再调插件
# （orchestrator/router.py:223-228 的 HINT_GUARD_DECISION 明写了这条规则）。
# 评测却把原话直接喂给 selector，等于拿触发器去考一个只接收补全后问题的模块。
#
# 典型：「上个月呢」（id=39）的 GT 是 03+04+05，SQL 里有 order_time 过滤；
# 原话单轮选表只召回 product_event_log，但同 GT 的完整问法
# 「上个月卖的最多的产品」能选对 3 张答案表。
#
# 这里只做**逐条显式映射**，不用 looks_elliptical 自动批量替换：
# 那个函数按"≤12 字"判定，会把 38/85 条题（含「每个客户下了几单」这种
# 自足问法）误判成省略句，批量替换会毁掉题集。新增映射必须同时给出
# 同 GT 的等价完整问法，并在此注明依据。
QUESTION_OVERRIDES = {
    "上个月呢": "上个月卖的最多的产品",   # id=39，与多条完整问法同 GT(03,04,05)
}


def platform_db():
    p = os.environ.get("PLATFORM_DB") or os.path.join(
        ROOT, "data", "platform", "platform.db")
    return p if os.path.isfile(p) else ""


def load_cases(db_path):
    """→ [(question, {表名})]。表名取自 pattern.tables 或 SQL 的 FROM/JOIN。"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(query_pattern)")]
        if "question" not in cols:
            return []
        rows = conn.execute("SELECT * FROM query_pattern").fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    out = []
    for r in rows:
        q = (r["question"] or "").strip()
        if not q:
            continue
        # 省略句 → 线上实际传给 nl2s 的补全问法（见 QUESTION_OVERRIDES 注释）
        question_used = QUESTION_OVERRIDES.get(q, q)
        gt = set()
        raw = r["tables"] if "tables" in cols else ""
        if raw:
            try:
                v = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(v, dict):
                    v = v.get("tables") or list(v)
                if isinstance(v, list):
                    gt = {str(x).strip(" `") for x in v if x}
            except (ValueError, TypeError):
                pass
        sql = ((r["sql_text"] if "sql_text" in cols else "") or "").replace(chr(96), "")
        if not gt:
            gt = set(_TBL.findall(sql))
        # 剔除 CTE 临时名（如 cat_tree）——它不是表，不该进 GT。
        # 用 SQL 的 WITH 定义反查，只删确实被定义为 CTE 的名字，不动真表。
        ctes = set(_CTE.findall(sql))
        if ctes:
            gt = {t for t in gt if t not in ctes}
        if gt:
            out.append((question_used, gt))
    return out


def _supplement(db, question, store):
    if store is None:
        return []
    try:
        return [r.get("table_name") for r in
                store.search_text(db, question, k=5, kinds=("table",), embed=False)
                if r.get("table_name")]
    except Exception:  # noqa: BLE001
        return []


def evaluate(cases, db, catalog_dir, supplement=None, store=None):
    index = S.load_index(catalog_dir, db)
    if not index:
        return None
    glossary = S.load_glossary(catalog_dir, db)
    relations = S.load_relations(catalog_dir, db)
    names = {str(t.get("name")) for t in index["tables"]}
    n = top1 = top3 = cover = 0
    misses = []
    for q, gt in cases:
        sup = [t for t in _supplement(db, q, store) if t in names] if supplement else []
        d = S.select_tables_detail(q, index, glossary=glossary,
                                   relations=relations, k=6, max_tables=6,
                                   supplement=sup)
        picked = list(d.get("tables") or [])
        n += 1
        top1 += bool(picked) and picked[0] in gt
        hit3 = bool(set(picked[:3]) & gt)
        top3 += hit3
        cover += (gt <= set(picked))
        if not hit3:
            misses.append((q, sorted(gt), picked[:4]))
    return {"n": n, "top1": top1, "top3": top3, "cover": cover, "misses": misses}


def main(argv=None):
    ap = argparse.ArgumentParser(description="选表召回评测（真实缓存问法）")
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="")
    ap.add_argument("--supplement", action="store_true",
                    help="额外测已下线的 RAG 补表通道（生产默认不接）")
    ap.add_argument("--strict", action="store_true",
                    help="Top3 低于 95%% 时 exit 1")
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    pdb = platform_db()
    if not pdb:
        print("[跳过] 找不到平台缓存库（data/platform/platform.db）")
        return 0
    cases = load_cases(pdb)
    if not cases:
        print("[跳过] query_pattern 里没有可用样本")
        return 0

    catalog_dir = args.catalog_dir or os.path.join(ROOT, "data", "catalog")
    store = None
    if args.supplement:
        try:
            from pluginlib.schema_store import SchemaStore
            store = SchemaStore()
        except Exception:  # noqa: BLE001
            store = None
    try:
        rep = evaluate(cases, args.db, catalog_dir,
                       supplement=args.supplement, store=store)
    finally:
        if store is not None:
            store.close()
    if rep is None:
        print("[跳过] catalog 里没有库 %s 的表索引" % args.db)
        return 0

    n = rep["n"]
    print("样本 %d 条（来源：平台缓存真实问法）" % n)
    print("Top1 准确率  %.1f%% (%d/%d)" % (100.0*rep["top1"]/n, rep["top1"], n))
    print("Top3 命中率  %.1f%% (%d/%d)" % (100.0*rep["top3"]/n, rep["top3"], n))
    print("全覆盖       %.1f%% (%d/%d)" % (100.0*rep["cover"]/n, rep["cover"], n))
    if rep["misses"]:
        print("")
        print("Top3 未命中 %d 条（前 8）：" % len(rep["misses"]))
        for q, gt, picked in rep["misses"][:8]:
            print("  · %s" % q[:44])
            print("      应为 %s / 选中 %s" % (",".join(gt), ",".join(picked)))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, ensure_ascii=False, indent=2)
        print("\n报告：%s" % args.json)
    if args.strict and rep["top3"] < 0.95 * n:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())