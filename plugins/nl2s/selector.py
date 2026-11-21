# -*- coding: utf-8 -*-
"""阶段 a：catalog 选表。

纯 Python BM25Okapi，**绝不调用 LLM**，预算 <200ms。
中文连续串切 1-gram + 2-gram，英文/数字按 [a-z0-9_] 整词切。

数据来源（全部来自 contract 第 7 节约定的 catalog）：
  <catalog_dir>/<db>/_index.json      表级摘要 {name, rows, cols, zh_desc, keywords}
  <catalog_dir>/<db>/_glossary.json   可选的业务术语表 {terms, tables, formula}
  <catalog_dir>/<db>/00_表间关系.md   可选的 JOIN 规则（用于外键补全 + JOIN 提示）

_glossary.json 不存在时自动降级为纯 BM25（不报错）。
"""
import json
import math
import os
import re

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9_]+")
_CJK_ONLY = re.compile(r"^[\u4e00-\u9fff]+$")
_REL_RE = re.compile(r"^\s*-\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)\s*=\s*([A-Za-z0-9_]+)\.")
_TABLE_RE = re.compile(r"^\d+_(?:dim|fact)_(.+)$")


def tokenize(text):
    """中文：连续串切 1-gram + 2-gram；英文数字：整词小写。"""
    text = (text or "").lower()
    toks = []
    for m in _TOKEN_RE.finditer(text):
        w = m.group(0)
        if _CJK_ONLY.match(w):
            toks.extend(list(w))
            toks.extend(w[i:i + 2] for i in range(len(w) - 1))
        else:
            toks.append(w)
    return toks


class BM25Okapi(object):
    """经典 BM25（k1=1.5, b=0.75），约 40 行。"""

    def __init__(self, docs, k1=1.5, b=0.75):
        self.k1 = k1
        self.b = b
        self.docs = [tokenize(d) for d in docs]
        self.n = len(self.docs)
        self.avgdl = sum(len(d) for d in self.docs) / float(max(self.n, 1))
        df = {}
        for d in self.docs:
            for t in set(d):
                df[t] = df.get(t, 0) + 1
        self.idf = {t: math.log(1 + (self.n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.tf = []
        for d in self.docs:
            c = {}
            for t in d:
                c[t] = c.get(t, 0) + 1
            self.tf.append(c)

    def score(self, query, i):
        tf = self.tf[i]
        dl = len(self.docs[i])
        total = 0.0
        for t in tokenize(query):
            if t not in tf:
                continue
            f = tf[t]
            total += self.idf.get(t, 0.0) * (f * (self.k1 + 1)) / (
                f + self.k1 * (1 - self.b + self.b * dl / max(self.avgdl, 1e-9)))
        return total


# --------------------------------------------------------------------------
# catalog 读取（全部带容错：文件缺失就返回空，不抛异常）
# --------------------------------------------------------------------------
def _db_dir(catalog_dir, db):
    return os.path.join(catalog_dir, db) if db else catalog_dir


def load_index(catalog_dir, db):
    """读 _index.json。返回 {"db":…, "tables":[…]} 或 None。"""
    p = os.path.join(_db_dir(catalog_dir, db), "_index.json")
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(data, list):
        data = {"db": db, "tables": data}
    if not isinstance(data, dict) or not data.get("tables"):
        return None
    # 把每张表 .md 正文挂到表条目上（_doc_of 会拼进 BM25 文档）。
    # 正文含「取值」列样本——实体词（iPhone/小米/品牌名）只有这里有。
    # 单文件都是 KB 级，11 张表一次读入 <5ms，不碰 200ms 选表预算。
    for t in data["tables"]:
        name = str(t.get("name") or "")
        body = _read_table_md(catalog_dir, db, name)
        if body:
            t["_md"] = body
    return data


def _read_table_md(catalog_dir, db, name, cap=8000):
    p = os.path.join(_db_dir(catalog_dir, db), name + ".md")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read(cap)
    except OSError:
        return ""


def load_glossary(catalog_dir, db):
    """读 _glossary.json。不存在返回 []（降级为纯 BM25）。"""
    p = os.path.join(_db_dir(catalog_dir, db), "_glossary.json")
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get("glossary") or []
    out = []
    for g in data if isinstance(data, list) else []:
        if not isinstance(g, dict):
            continue
        terms = [str(t) for t in (g.get("terms") or []) if str(t).strip()]
        tables = [str(t) for t in (g.get("tables") or []) if str(t).strip()]
        if terms and tables:
            out.append({"terms": terms, "tables": tables,
                        "formula": str(g.get("formula") or "")})
    return out


def load_relations(catalog_dir, db):
    """解析 00_表间关系.md，返回 {子表: [(父表, 子表列), …]}。

    行格式固定为「A.x = B.y」，约定 B 是被引用的外键目标表。
    """
    p = os.path.join(_db_dir(catalog_dir, db), "00_表间关系.md")
    rel = {}
    try:
        with open(p, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return rel
    for ln in lines:
        m = _REL_RE.match(ln)
        if not m:
            continue
        child, col, parent = m.group(1), m.group(2), m.group(3)
        if child == parent:
            continue
        rel.setdefault(child, [])
        if (parent, col) not in rel[child]:
            rel[child].append((parent, col))
    return rel


def parent_tables(relations):
    """所有被引用的外键目标表集合。"""
    out = set()
    for parents in (relations or {}).values():
        for parent, _col in parents:
            out.add(parent)
    return out


# --------------------------------------------------------------------------
# 选表
# --------------------------------------------------------------------------
def _doc_of(t):
    kw = t.get("keywords") or []
    parts = [str(t.get("name") or ""), str(t.get("zh_desc") or ""),
             " ".join(str(k) for k in kw)]
    # 表 .md 正文（含「取值」列样本）也是文档的一部分：
    # _index.json 的 keywords 只有列名和少数概括词，实体词（iPhone/小米/品牌名）
    # 都在取值样本里——不进文档的话，实体问法在选表就拿 0 分
    # （实测踩过：「iPhone 卖了多少件」→ top_score 0.00 → NO_SCHEMA_FOUND）。
    md = str(t.get("_md") or "")
    if md:
        parts.append(md)
    return " ".join(parts)


def select_tables_detail(question, index, glossary=None, relations=None,
                         k=3, max_tables=4, min_score=0.8):
    """选表主逻辑。

    返回 dict:
      tables     选中表名（BM25 Top-k + 外键补全 + 连通性裁剪，最多 max_tables 张）
      scores     每张表的分数（含 glossary 加权）
      glossary   命中的业务术语条目
      fk_added   因外键补全追加的表
      join_hints 选中表之间的 JOIN 条件（"A.col = B.col"）
      top_score  最高分

    三条硬规则：
      1. 外键目标表受保护：超预算时丢分低的普通表，不丢外键表；
      2. 外键补全在**裁剪之后**按最终集合重算，不能补进来又被挤掉；
      3. 结果必须连通：和主表断开的分支直接剪掉（否则模型会自己编 JOIN）。
    """
    tables = list((index or {}).get("tables") or [])
    empty = {"tables": [], "scores": {}, "glossary": [], "fk_added": [],
             "join_hints": [], "top_score": 0.0}
    if not tables:
        return empty

    names = [str(t.get("name") or "") for t in tables]
    name2i = {n: i for i, n in enumerate(names)}
    bm = BM25Okapi([_doc_of(t) for t in tables])

    ql = (question or "").lower()
    scores = {n: bm.score(question, i) for i, n in enumerate(names)}

    # 业务术语命中：给该条 tables 里的表 +100，绝对压制 BM25 分
    hits = []
    for g in (glossary or []):
        matched = [t for t in g["terms"] if t.lower() in ql]
        if not matched:
            continue
        hits.append({"term": matched[0], "tables": list(g["tables"]),
                     "formula": g.get("formula", "")})
        for tn in g["tables"]:
            if tn in scores:
                scores[tn] = scores[tn] + 100.0

    ranked = sorted(names, key=lambda n: (-scores[n], names.index(n)))
    top_score = scores[ranked[0]] if ranked else 0.0
    if top_score < min_score and not hits:
        return dict(empty, scores=scores, top_score=top_score)

    picked = [n for n in ranked if scores[n] > 0][:k]
    if not picked:
        picked = ranked[:k]
    primary = picked[0]

    # 先裁剪到 max_tables（此时还不知道外键），再补外键，再裁一次
    picked = picked[:max_tables]
    picked = _with_fk(picked, relations, max_tables, scores)
    picked = _keep_connected(picked, relations, primary, scores)
    picked = picked[:max_tables]
    # 主表必须排第一。实测：补外键后顺序被打乱，模型会把「各城市订单数」
    # 理解成对 05_fact_order_item（明细表，没有 city 列）分组，生成错 SQL。
    # 顺序本身就是给模型的强信号——第一个就是"问题主体"。
    if primary in picked:
        picked = [primary] + [n for n in picked if n != primary]

    fk_set = set(picked) & parent_tables(relations)
    join_hints = []
    hint_set = set(picked)
    for child in picked:
        for parent, col in (relations or {}).get(child, []):
            if parent in hint_set:
                pcol = fk_col_for(parent)
                if col and pcol:
                    join_hints.append("%s.%s = %s.%s" % (child, col, parent, pcol))

    return {"tables": picked, "scores": scores, "glossary": hits,
            "fk_added": [n for n in picked if n in fk_set and n not in ranked[:k]],
            "join_hints": join_hints, "top_score": top_score}


def _with_fk(picked, relations, max_tables, scores):
    """补外键目标表，超预算时丢分低的普通表（外键表受保护）。"""
    picked = list(picked)
    changed = True
    while changed:
        changed = False
        for n in list(picked):
            for parent, _col in (relations or {}).get(n, []):
                if parent in picked or parent not in scores:
                    continue
                if len(picked) < max_tables:
                    picked.append(parent)
                    changed = True
                else:
                    # 找一张既不是主表也不是外键目标的低分表替换掉
                    protected = {p for m in (relations or {}).values() for p, _c in m}
                    droppable = [x for x in picked[1:] if x not in protected]
                    if droppable:
                        picked.remove(min(droppable, key=lambda x: scores[x]))
                        picked.append(parent)
                        changed = True
    return picked


def _keep_connected(picked, relations, primary, scores):
    """只保留与主表在 JOIN 图上连通的部分，防止模型对不存在的关系瞎 JOIN。"""
    picked = list(picked)
    if not picked or primary not in picked:
        return picked
    edges = {}
    for child, parents in (relations or {}).items():
        for parent, _col in parents:
            edges.setdefault(child, set()).add(parent)
            edges.setdefault(parent, set()).add(child)
    seen = {primary}
    stack = [primary]
    while stack:
        cur = stack.pop()
        for nb in edges.get(cur, ()):  # 无向遍历：JOIN 方向不影响连通性
            if nb in picked and nb not in seen:
                seen.add(nb)
                stack.append(nb)
    # 断开的分支直接剪掉（主表永远保留）
    return [n for n in picked if n in seen]


def fk_col_for(table):
    """目标表上的主键列名：03_dim_product → product_id。"""
    m = _TABLE_RE.match(table)
    return (m.group(1) + "_id") if m else ""


def select_tables(question, index):
    """契约阶段 a 的公开函数：question + _index.json → 表名列表（≤3 + 外键）。"""
    return select_tables_detail(question, index)["tables"]
