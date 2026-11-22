# -*- coding: utf-8 -*-
"""表结构知识 RAG：从真实 schema 生成六段式文档 → 切块入向量库 → 检索喂 SQL LLM。

设计背景（用户的 RAG 知识库文档格式）
------------------------------------
用户提供了一套六段式表结构文档（表名/业务描述/字段说明/业务规则/表间关联/
核心红线/常用查询示例），实测对 Text2SQL 极有效——因为「红线 + 正反例」是
few-shot 里最强的约束。本模块把这套写法做成可复用管线：

    真实 catalog/*.md + semantics/*.json  ──generate()──>  六段式 md
        ──ingest()──>  kb.sqlite（父段 1200 / 子段 300，向量化）
        ──retrieve()──>  glossary_hits ──> prompt_builder._header() 注入

三条铁律（对应项目踩过的坑）
---------------------------
1. **零编造**：所有表名/字段名/状态值必须来自 catalog 与 semantics，
   生成器只做「搬运 + 组版」，不调用 LLM 自由发挥。
   否则就是 8843 字符 schema 编造 c.city_name 的加强版。
2. **不另起真相源**：生成内容源于 catalog + semantics（已被 catalog_fresh
   和 semantics_lint 对账），生成后 lint 再校验一遍引用是否存在。
3. **不破 prompt 预算**：检索结果转成短 glossary_hits（term/tables/formula），
   走现成注入口，不整段塞进 prompt（2000 字符硬上限）。

离线可测：ingest/retrieve 都接受注入的 embed_fn，测试用 fake 不依赖 Ollama。
"""
import os
import re

# ---------------------------------------------------------------- 路径
_CATALOG_DEFAULT = None
_SEMANTICS_DEFAULT = None


def _roots():
    """catalog / semantics 根目录，相对项目根。可注入便于测试。"""
    global _CATALOG_DEFAULT, _SEMANTICS_DEFAULT
    if _CATALOG_DEFAULT is None:
        here = os.path.dirname(os.path.abspath(__file__))
        root = os.path.dirname(os.path.dirname(here))  # plugins/nl2s -> 项目根
        _CATALOG_DEFAULT = os.path.join(root, "data", "catalog")
        _SEMANTICS_DEFAULT = os.path.join(root, "data", "semantics")
    return _CATALOG_DEFAULT, _SEMANTICS_DEFAULT


# ---------------------------------------------------------------- catalog 解析
_FIELD_ROW = re.compile(r"^\|\s*([A-Za-z_][\w]*)\s*\|([^|]*)\|([^|]*)\|([^|]*)\|")
_TABLE_TITLE = re.compile(r"^##\s+([^\s（(]+)")


def parse_table_md(md):
    """从 catalog 单表 md 解析出 {name, pk, fks, columns:[{name,type,desc,values}]}。"""
    out = {"name": "", "pk": "", "fks": [], "columns": []}
    for ln in (md or "").splitlines():
        s = ln.strip()
        m = _TABLE_TITLE.match(s)
        if m:
            out["name"] = m.group(1)
            continue
        if s.startswith("主键"):
            # catalog 里两种写法都有：「主键 order_id」和「主键：order_id」
            out["pk"] = re.sub(r"^主键\s*[:：]?\s*", "", s).strip()
            continue
        if s.startswith("外键"):
            out["fks"].append(s)
            continue
        m = _FIELD_ROW.match(s)
        if m:
            name, typ, desc, vals = [x.strip() for x in m.groups()]
            if name == "字段":
                continue
            out["columns"].append({"name": name, "type": typ,
                                   "desc": desc, "values": vals})
    return out


def parse_relations(md):
    """从 00_表间关系.md 抠出 JOIN 条件列表。"""
    out = []
    for ln in (md or "").splitlines():
        s = ln.strip()
        if s.startswith("-") and "=" in s:
            rel = s.lstrip("- ").strip()
            if re.match(r"[\w]+\.[\w]+\s*=\s*[\w]+\.[\w]+", rel):
                out.append(rel)
    return out


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


# ---------------------------------------------------------------- 六段式生成
def _short_desc(name, info, sem):
    """业务描述：只拼装 catalog 已知事实，不编造。"""
    src = (sem or {}).get("source") or {}
    bits = ["一行代表一条 `%s` 记录" % name]
    if info.get("pk"):
        bits.append("主键 `%s`" % info["pk"])
    if info.get("columns"):
        bits.append("共 %d 个字段" % len(info["columns"]))
    if src.get("table") == name:
        bits.append("是库级默认事实表，时间列 `%s`" % src.get("time_column", "?"))
    return "；".join(bits) + "。"


def _rules_from_sem(sem, table):
    """业务规则 + 口径：从 semantics 的 status_groups / metrics.counter_examples 生成。"""
    lines = []
    groups = (sem or {}).get("status_groups") or {}
    if groups:
        lines.append("- 状态口径组（口径唯一来源）：")
        for k, vals in groups.items():
            lines.append("  - `%s` = %s" % (k, "/".join(vals)))
    for m in (sem or {}).get("metrics") or []:
        # 只保留以本表为 base 的指标；金指标 expr 里引用的其他表由 JOIN 段覆盖
        if table != (m.get("base") or "").split()[0]:
            continue
        lines.append("- 指标 `%s`（%s）：`%s`，单位 %s"
                     % (m.get("key"), m.get("name"), m.get("expr"),
                        m.get("unit") or "-"))
        for ce in m.get("counter_examples") or []:
            lines.append("  - 问：%s → %s" % (ce.get("q"), ce.get("a")))
    return lines


def _redlines(sem, relations, table):
    """核心红线：只写有证据的约束，不臆造。"""
    lines = []
    src = (sem or {}).get("source") or {}
    if src.get("table") == table and src.get("time_column"):
        lines.append("- 时间过滤用本表 `%s`，不要跨表混用时间字段。"
                     % src["time_column"])
    groups = (sem or {}).get("status_groups") or {}
    if groups:
        lines.append("- 状态值必须照抄口径组枚举，禁止按中文直译新造状态值。")
    joins = [r for r in relations if table in r]
    if joins:
        lines.append("- JOIN 只能用「表间关系」列出的条件，不许猜 ON。")
    for m in (sem or {}).get("metrics") or []:
        if table not in (m.get("base") or ""):
            continue
        for f in m.get("filters") or []:
            lines.append("- 指标 `%s` 必须带过滤：`%s`。" % (m["key"], f))
    return lines[:12]   # 防膨胀


def _examples(info, sem, table):
    """常用查询示例：从 catalog 字段与 semantics 口径拼确定性模板，不编造列名。"""
    cols = [c["name"] for c in info.get("columns") or []]
    lines = []
    if info.get("pk") and cols:
        lines.append("- 按主键取一行：`SELECT * FROM %s WHERE %s = ? LIMIT 1`"
                     % (table, info["pk"]))
    if (sem or {}).get("source", {}).get("time_column") in cols and info.get("pk"):
        tc = sem["source"]["time_column"]
        lines.append("- 按时间倒序：`SELECT * FROM %s ORDER BY %s DESC LIMIT 100`"
                     % (table, tc))
    return lines


def generate_table_doc(db, table, catalog_dir=None, semantics_dir=None):
    """生成单表六段式 markdown。字段/状态全部来自真实 schema。"""
    cat, sem_root = _roots()
    catalog_dir = catalog_dir or cat
    semantics_dir = semantics_dir or sem_root
    md = _read(os.path.join(catalog_dir, db, table + ".md"))
    if not md:
        return ""
    info = parse_table_md(md)
    sem_path = os.path.join(semantics_dir, db + ".json")
    sem = {}
    if os.path.exists(sem_path):
        import json
        try:
            with open(sem_path, encoding="utf-8") as f:
                sem = json.load(f)
        except (ValueError, OSError):
            sem = {}
    rel = parse_relations(_read(os.path.join(catalog_dir, db, "00_表间关系.md")))

    out = ["# %s（%s）" % (table, info.get("name") or table), ""]
    out += ["【表名】%s" % table, ""]
    out += ["【业务描述】" + _short_desc(table, info, sem), ""]
    out += ["【字段说明】"]
    for c in info["columns"]:
        line = "- %s: %s" % (c["name"], c["desc"] or c["type"])
        if c["values"]:
            line += "（取值：%s）" % c["values"]
        out.append(line)
    out += [""]
    out += ["【业务规则】"]
    out += _rules_from_sem(sem, table) or ["- 无额外口径约束。"]
    out += [""]
    out += ["【表间关联】"]
    out += ["- %s" % r for r in rel if table in r] or ["- 无外键关联。"]
    out += [""]
    out += ["【核心红线】"]
    out += _redlines(sem, rel, table) or ["- 无特殊红线。"]
    out += [""]
    out += ["【常用查询示例】"]
    out += _examples(info, sem, table) or ["- 无示例。"]
    return "\n".join(out)


def generate_db_docs(db, catalog_dir=None, semantics_dir=None):
    """整库六段式文档：[(title, text)]，供 ingest 使用。"""
    cat, _ = _roots()
    catalog_dir = catalog_dir or cat
    dbdir = os.path.join(catalog_dir, db)
    if not os.path.isdir(dbdir):
        return []
    out = []
    for fn in sorted(os.listdir(dbdir)):
        if not fn.endswith(".md") or fn.startswith("00_"):
            continue
        table = fn[:-3]
        # 只收真表：catalog 里还有 _prompt.md 等非表文档，不能当表生成
        if not re.match(r"^\d{2}_[a-z_]+$", table):
            continue
        text = generate_table_doc(db, table, catalog_dir, semantics_dir)
        if text:
            out.append(("%s - %s 表结构知识" % (db, table), text))
    return out


def lint_doc(text, db, catalog_dir=None, semantics_dir=None):
    """校验生成文档引用的表/字段都真实存在。返回问题列表（空=通过）。"""
    cat, sem_root = _roots()
    catalog_dir = catalog_dir or cat
    semantics_dir = semantics_dir or sem_root
    problems = []
    dbdir = os.path.join(catalog_dir, db)
    known_tables = set()
    if os.path.isdir(dbdir):
        known_tables = {fn[:-3] for fn in os.listdir(dbdir)
                        if fn.endswith(".md") and re.match(r"^\d{2}_", fn)}
    # 配置里的合法标识：状态组名、指标 key —— 它们不是表/字段，不能判编造
    import json
    sp = os.path.join(semantics_dir, db + ".json")
    sem = {}
    if os.path.exists(sp):
        try:
            with open(sp, encoding="utf-8") as f:
                sem = json.load(f)
        except (ValueError, OSError):
            pass
    config_ids = set((sem.get("status_groups") or {}).keys())
    config_ids |= {m.get("key") for m in (sem.get("metrics") or []) if m.get("key")}
    # 文档里的反引号内容应是已知表名、字段名或配置标识
    for tok in re.findall(r"`([^`]+)`", text or ""):
        if "." in tok or "=" in tok or " " in tok:
            continue
        if tok in known_tables or tok in config_ids:
            continue
        # 字段：在任一表 md 里出现过就算已知
        if any(re.search(r"\|\s*%s\s*\|" % re.escape(tok),
                         _read(os.path.join(dbdir, t + ".md"))) for t in known_tables):
            continue
        problems.append("未识别引用：`%s`" % tok)
    return problems


# ---------------------------------------------------------------- 入库 / 检索
def chunk_overlap(text, parent_max=1200, overlap=160):
    """带相邻重叠的父子切块：下一块开头重复上一块尾部 overlap 字符。

    为什么必须重叠：项目自带 chunker 零重叠，红线/口径常写成跨块的两行
    （「算商品销售额必须用 subtotal」+「绝不能用 pay_amount」），一刀切
    会把正反例拆到两块，检索只命中一半 → 模型只看到禁令看不到正解。
    重叠保证任何跨块的完整语义在某个块里是完整的。

    返回 [{parent, children, heading}]，与 kb.chunker.chunk_document 同构。
    """
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return []
    # 按 Markdown 标题分节，节内按空行段落打包
    sections, cur_head, buf = [], "", []
    for ln in text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*?)\s*$", ln)
        if m:
            if buf:
                sections.append((cur_head, "\n".join(buf)))
                buf = []
            cur_head = m.group(2)
        else:
            buf.append(ln)
    if buf:
        sections.append((cur_head, "\n".join(buf)))

    def pack(paras, cap):
        blocks, cur = [], ""
        for p in paras:
            p = p.strip()
            if not p:
                continue
            if cur and len(cur) + len(p) + 1 > cap:
                blocks.append(cur)
                cur = p
            else:
                cur = (cur + "\n" + p) if cur else p
        if cur:
            blocks.append(cur)
        return blocks

    out = []
    for head, body in sections:
        paras = re.split(r"\n\s*\n", body)
        blocks = pack(paras, parent_max)
        for i, b in enumerate(blocks):
            if i > 0 and overlap > 0:
                # 上一块尾部整行回退，取 <=overlap 字符；保证不切碎一行
                tail_lines = blocks[i - 1].splitlines()
                prefix, used = [], 0
                for ln in reversed(tail_lines):
                    if used + len(ln) + 1 > overlap:
                        break
                    prefix.insert(0, ln)
                    used += len(ln) + 1
                if prefix:
                    b = "\n".join(prefix) + "\n" + b
            children = pack(b.splitlines(), 300)
            out.append({"parent": b, "children": children, "heading": head})
    return out


def ingest(db, store, embed_fn, catalog_dir=None, semantics_dir=None,
           docs=None, overlap=160):
    """把生成的六段式文档切块入向量库（相邻块重叠 overlap 字符）。

    store: kb.kbcore.kbstore.KBStore 实例（可传临时路径测试）
    embed_fn(list[str]) -> list[list[float]]
    返回 {"docs": n, "chunks": n, "skipped": n}，重复内容按 hash 跳过。
    """
    docs = docs if docs is not None else generate_db_docs(db, catalog_dir, semantics_dir)
    added_docs = added_chunks = skipped = 0
    import hashlib
    for title, text in docs:
        problems = lint_doc(text, db, catalog_dir, semantics_dir)
        if problems:
            skipped += 1
            continue
        h = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if store.has_hash(h):
            skipped += 1
            continue
        pieces = chunk_overlap(text, overlap=overlap)
        if not pieces:
            skipped += 1
            continue
        children, parents, headings = [], [], []
        for p in pieces:
            for child in p.get("children") or []:
                children.append(child)
                parents.append(p.get("parent") or "")
                headings.append(p.get("heading") or "")
        if not children:
            skipped += 1
            continue
        vecs = embed_fn(children)
        doc_id = store.add_doc(title, "schema://%s/%s" % (db, title),
                               "md", len(text), h, "schema-rag")
        items = [(i, parents[i], children[i], headings[i],
                  _pack_vec(vecs[i])) for i in range(len(children))]
        store.add_chunks(doc_id, items)
        added_docs += 1
        added_chunks += len(items)
    return {"docs": added_docs, "chunks": added_chunks, "skipped": skipped}


def _pack_vec(vec):
    """float 列表 -> float32 BLOB，与 kbstore/embedder 约定一致。"""
    if vec is None:
        return None
    try:
        import numpy as np
        return np.asarray(vec, dtype="float32").tobytes()
    except ImportError:  # 无 numpy 时用 struct，保证离线可用
        import struct
        return struct.pack("<%df" % len(vec), *[float(x) for x in vec])


def retrieve(question, store, top_k=3, embed_fn=None, budget_chars=260,
             exclude_terms=None):
    """检索表结构知识，转成 glossary_hits 兼容格式。

    budget_chars：注入 prompt 的总字符预算（默认 260）。
    为什么必须限：prompt 硬上限 2000，glossary 每多 1 字符就挤掉 1 字符
    表结构。实测注入 2 条未限长结果把 render_mode 打到 compact+truncate，
    paid_amount 字段被截掉——模型看不见字段就会编造（8843 事故翻版）。
    """
    from plugins.kb.kbcore import retriever
    hits = retriever.search(question, store, top_k=top_k, embed_fn=embed_fn)
    out, seen, used = [], set(), 0
    for h in hits:
        # 只吃本模块入库的文档：title 含「表结构知识」，
        # 不混入用户上传的差旅制度等文档。
        title = str(h.get("title") or "")
        if "表结构知识" not in title:
            continue
        parent = h.get("parent") or h.get("snippet") or ""
        tables = sorted(set(re.findall(r"\b\d{2}_[a-z_]+\b", parent)))
        term = title.split(" - ")[-1].replace("表结构知识", "").strip()
        term = term or "表结构"
        if term in seen or term in set(exclude_terms or []):
            continue
        formula = _condense(parent, limit=90)
        if not formula:
            continue
        # 单条开销 = "- term：用 tables，参考口径 formula\n"
        cost = len(term) + len("、".join(tables[:4])) + len(formula) + 12
        if used + cost > budget_chars:
            continue
        seen.add(term)
        used += cost
        out.append({"term": term, "tables": tables[:4], "formula": formula,
                    "source": "schema_rag"})
    return out


def _condense(parent, limit=240):
    """把父段压成几句真口径（进 prompt 的是这几句，不是整段模板）。

    只挑带业务约束的整行：必须/禁止/不能/红线/口径/取值/单位/不含/不算。
    不挑「【业务规则】」「状态口径组（口径唯一来源）」这种标题行——它们
    没有可执行信息，只会浪费预算并让模型以为这就是口径。
    """
    strong = re.compile(r"必须|禁止|不能|不许|绝不能|不要|只能用|只用|排除|不含|不算")
    weak = re.compile(r"口径|单位|优先")
    picked_strong, picked_weak = [], []
    for ln in (parent or "").splitlines():
        s = ln.strip().lstrip("- ").strip()
        if len(s) < 8 or s.startswith(("【", "#", "|")):
            continue
        if re.match(r"^[\w]+\s*[:：]", s):   # 字段说明行 "city: 城市..." 跳过
            continue
        if s.endswith(("：", ":")):          # 空标题行 "状态口径组："，无内容
            continue
        if strong.search(s):
            picked_strong.append(s)
        elif weak.search(s):
            picked_weak.append(s)
    picked = (picked_strong or picked_weak)[:3]
    if not picked:
        return ""
    return "；".join(picked)[:limit]
