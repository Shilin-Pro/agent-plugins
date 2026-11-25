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
                         k=3, max_tables=4, min_score=0.8, supplement=None,
                         primary_override=None):
    """选表主逻辑。

    返回 dict:
      tables     选中表名（BM25 Top-k + 外键补全 + 连通性裁剪，最多 max_tables 张）
      supplement_added  RAG 补进来的表（只补候选，不参与排序）
      scores     每张表的分数（含 glossary 加权）
      glossary   命中的业务术语条目
      fk_added   因外键补全追加的表
      join_hints 选中表之间的 JOIN 条件（"A.col = B.col"）
      top_score  最高分
      primary    主表（问题主体）
      primary_source  主表来源："override"（LLM 仲裁）/"hint"（规则）/"bm25"

    primary_override：主表仲裁器（primary_arbiter.py）在规则判不准时，
    用一次单跳 LLM 判"问题主体在哪张表"，把表名从这里传进来。
    采纳条件：表名必须在候选评分里（仲裁层也可能幻觉出不存在的表）；
    采纳后跳过 _primary_is_reasonable 门槛——那道门槛防的是关键词规则
    误判，而仲裁只在规则判不准（门控触发）时才发生。

    三条硬规则：
      1. 外键目标表受保护：超预算时丢分低的普通表，不丢外键表；
      2. 外键补全在**裁剪之后**按最终集合重算，不能补进来又被挤掉；
      3. 结果必须连通：和主表断开的分支直接剪掉（否则模型会自己编 JOIN）。
    """
    tables = list((index or {}).get("tables") or [])
    empty = {"tables": [], "scores": {}, "glossary": [], "fk_added": [],
             "join_hints": [], "top_score": 0.0, "supplement_added": [],
             "supplement_rejected": [], "bridge_added": [],
             "pre_cut": [],
             "primary": None, "primary_source": "none"}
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

    # 实体强召回（2026-11-22 修订）：算数题必须让事实表进候选，但**不改排序**。
    #
    # 为什么不再给分数（同日实测踩坑）：给"所有事实表"加分时，
    # 07_fact_shipment 的 BM25 只有 1.4 分，靠 +70 冲到 71.4，
    # 把真正该用的 08_fact_refund（16.1 分）挤到第 5——
    # 「退款金额最多的订单」主表直接变成发货表，SQL 必然错。
    # 缺表是"少给"，改错排序是"给错"，后者危害大得多。
    # 现在只补候选，BM25 的排序原样保留。
    ranked = sorted(names, key=lambda n: (-scores[n], names.index(n)))
    recall = _fact_targets(question, names)
    top_score = scores[ranked[0]] if ranked else 0.0
    if top_score < min_score and not hits:
        return dict(empty, scores=scores, top_score=top_score)

    picked = [n for n in ranked if scores[n] > 0][:k]
    if not picked:
        picked = ranked[:k]
    # 主表仲裁（2026-11-24）：规则判不准时，primary_arbiter 用一次单跳 LLM
    # 判"问题主体在哪张表"，经 primary_override 传入。只在表名确实在候选
    # 评分里时采纳——仲裁层也可能幻觉出 catalog 没有的表名。
    override = str(primary_override or "").strip()
    override_ok = bool(override) and override in scores
    hint = override if override_ok else _primary_hint(question, names, glossary_hits=hits)
    # 主表优先占位：先让它进 picked，再谈其它召回（k<max_tables 时必有一格）
    if hint and hint not in picked and len(picked) < max_tables:
        picked.append(hint)
    elif override_ok and hint not in picked and picked:
        # 候选已满（k==max_tables）：挤掉分数最低的普通表给仲裁结果让位。
        # 仲裁只发生在"主体可能判错"的题上，此时主体正确比多一张低分表重要；
        # 外键目标表不挤（它们是 JOIN 链的必需品，挤掉会断链）。
        cands = [x for x in picked if x != hint and x not in parent_tables(relations)]
        if cands:
            picked.remove(min(cands, key=lambda x: scores.get(x, 0.0)))
            picked.append(hint)
    primary = hint if (hint and hint in picked) else picked[0]
    # override 采纳后跳过合理性门槛；只有规则给出的 hint 才要过这道检查
    # （只有"算数题却拿维表当主表"才覆盖；其他情况保留 BM25 的第一名）
    if not override_ok and picked and not _primary_is_reasonable(question, picked[0], primary):
        primary = picked[0]
    primary_source = ("override" if (override_ok and primary == override)
                      else ("hint" if (hint and primary == hint) else "bm25"))
    # 裁剪前快照（2026-11-24）：k 截断 + 主表占位后的候选，尚未做任何连通裁剪。
    # 主表仲裁器（primary_arbiter）要从这里挑——detail["tables"] 已按
    # "当前主表"裁过，主表判错时事实表早被剪光，仲裁从残池里挑无米之炊
    # （实测「本月联想小新电脑买了多少台」k=5 只剩 03+01，04 不在池里）。
    pre_cut = list(picked)
    # 先剪掉与主表不连通的分支，腾出名额给真正必需的事实表
    # （实测：不先剪，「各个品牌卖出去多少钱」6 个名额被评价/支付/客户表占满，
    #   金额所在的 04_fact_order 补不进来）
    picked = _keep_connected(picked, relations, primary, scores)
    # 关键事实表被 k 截掉就补进来：只补不排，主表仍由 BM25/术语表/业务对象决定。
    recalled = []
    for t in recall:
        if t not in picked and len(picked) < max_tables:
            picked.append(t)
            recalled.append(t)


    # 先裁剪到 max_tables（此时还不知道外键），再补外键，再裁一次
    picked = picked[:max_tables]
    picked = _with_fk(picked, relations, max_tables, scores)
    picked = _keep_connected(picked, relations, primary, scores)
    picked = picked[:max_tables]
    # 桥表补全试过又撤了（2026-11-24）：结构上 03→04 既可以经 05_fact_order_item
    # 也可以经 09_fact_review（都 2 跳、都同时挂 03+04），纯结构分不出哪张是业务
    # 必需的桥，实测 13 道交易题全补成评价表、净增 13 张噪声、GT 增益 0。
    # 真正解决问题的是 _ORDER_FACT_WORDS 里的交易动词——它让 05 在召回阶段就进池，
    # 不用等到裁剪之后再补。结构歧义不要用结构去猜。
    bridge_added = []
    # RAG 补表（supplement=）—— 生产链路已不接（2026-11-24），仅评测/实验路径使用。
    # 保留能力的原因：表数从 12 涨到上百时，"BM25 与图都没覆盖的冷门表"需要一条兜底；
    # 现在关掉是因为 85 题上有效补表率仅 1%、还多 2 张噪声（开/关 GT 完全等价）。
    # RAG 补表（2026-11-24 调整位置）：必须放在**最后一次裁剪之后**。
    # 之前放在裁剪前，补进来的表会占名额，把本来该用的表挤掉（实测全覆盖从
    # 95.3% 掉到 94.1%）。现在只填空位，绝不动已有排序——漏了是"少给"，
    # 挤掉是"给错"。
    #
    # 连通过滤（2026-11-24 晚）：补进来的表还必须与主表在 JOIN 图上 ≤2 跳，
    # 否则纯属噪声。实测（eval_supplement_ab，85 题）：不过滤时 5 道「商品/分类」
    # 题全被塞进 product_event_log（表块文本含"商品"，关键词召回无区分度），
    # GT 增益 0 而噪声 +8、断链题 2→7。补表的价值不在"多给"，在"补对"。
    hop_from_primary = {}
    if supplement and primary:
        _adj = {}
        for _child, _parents in (relations or {}).items():
            for _p, _col in _parents:
                _adj.setdefault(_child, set()).add(_p)
                _adj.setdefault(_p, set()).add(_child)
        hop_from_primary[primary] = 0
        _frontier, _h = [primary], 0
        while _frontier and _h < 2:
            _h += 1
            _next = []
            for _cur in _frontier:
                for _nb in _adj.get(_cur, ()):
                    if _nb not in hop_from_primary:
                        hop_from_primary[_nb] = _h
                        _next.append(_nb)
            _frontier = _next
    supp_added = []
    supp_rejected = []
    for t in (supplement or []):
        t = str(t or "")
        if not t or t in picked:
            continue
        if t not in scores:
            supp_rejected.append(t)          # catalog 里没有 → 脏名
            continue
        if t not in hop_from_primary:
            supp_rejected.append(t)          # 与主表连通性未知/超过 2 跳 → 噪声
            continue
        if len(picked) < max_tables:
            picked.append(t)
            supp_added.append(t)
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
            "pre_cut": pre_cut,
            "fk_added": [n for n in picked if n in fk_set and n not in ranked[:k]],
            "join_hints": join_hints, "top_score": top_score,
            "primary": primary, "primary_source": primary_source,
            "fact_recalled": recalled,
            "bridge_added": bridge_added,
            "supplement_added": supp_added,
            "supplement_rejected": supp_rejected}


def _is_fact(t):
    """表名形如 04_fact_xxx / fact_xxx 视为事实表。"""
    n = str(t or "").lower()
    return "_fact_" in n or n.startswith("fact_") or "_fact" == n[-5:]


def _is_dim(t):
    n = str(t or "").lower()
    return ("_dim_" in n or n.startswith("dim_")) and not _is_fact(t)


# 量词/金额词：出现即说明要"算数"，答案必须来自事实表。
# 为什么需要这条（2026-11-22 实测）：问「各个品牌分别卖出去多少钱」时，
# 03_dim_product 因为含「品牌」拿 15.73 分，而金额所在的 04_fact_order
# 只有 0.76 分（排第 8），k=3/5/6 全都截不到它 → prompt 里没有金额字段
# → 模型用 quantity*unit_price 硬凑，数值错但不报错。
# 这是"实体强召回"，不是调 k：调 k 到 8 才能捞到，但 8 张表会撑爆 prompt。
_METRIC_WORDS = (
    "多少钱", "金额", "销售额", "成交额", "营业额", "营收", "流水", "收入",
    "利润", "毛利", "成本", "单价", "价格", "均价", "客单价", "实付", "应付",
    "数量", "件数", "销量", "卖", "卖出", "卖出去了", "购买",
    "退款", "退货", "运费", "优惠", "折扣", "占比", "比率",
)
# 只属于"商品自身属性"的词：出现这些且没有交易动词时，主体是商品维表，
# 不该往事实表上拽（实测：「库存小于100的商品」BM25 正确选了 03_dim_product，
# 被宽泛的"数量"误触发强召回改成 05_fact_order_item，反而错）。
_PRODUCT_ATTR_WORDS = (
    "库存", "上架", "下架", "在售", "售价", "标价", "成本价", "商品状态",
    "状态为", "分类", "品类", "品牌有哪些",
)
# 纯维度词：只分组不计算时，可以只给维表
_DIM_ONLY_WORDS = ("清单", "名单", "有哪些", "列出", "明细列表")

# 业务对象词 → 事实表名关键词。**只用于召回，不参与排序**。
# 为什么不用加权：规则判不准"谁更重要"，把无关事实表顶上去就是灾难
# （实测：退款题给发货表 +70 分后主表变 07_fact_shipment）。
_FACT_TOPIC_HINTS = (
    (("退款", "退货", "退钱", "退单"), ("refund",)),
    (("支付", "付款", "实付", "收款"), ("payment",)),
    (("发货", "物流", "快递", "送达", "签收"), ("shipment",)),
    (("评价", "评分", "评论", "晒单"), ("review",)),
    (("状态变更", "操作人", "状态日志"), ("status_log",)),
)

# 订单级算数词：出现就补订单表/明细表（`价格/单价` 这类商品属性词不补，
# 否则「价格最高的商品」会被塞进订单表，诱导模型去 SUM 订单金额）。
_ORDER_FACT_WORDS = (
    "多少钱", "金额", "销售额", "成交额", "营业额", "营收", "流水", "收入",
    "利润", "毛利", "客单价", "实付", "应付", "销量", "件数", "数量",
    "卖", "卖出", "购买", "退款", "退货", "运费", "优惠", "折扣", "占比", "比率",
    # 交易动词（2026-11-24）：封闭类，几十个词封顶，不像商品名会无限增长。
    # 作用只是触发 _fact_targets 补候选（不改 BM25 排序），错了最多多给一张表。
    # 实测（85 题 + fresh-20261124）：补上这四个词，「买过X的客户」才可能召回到
    # 05_fact_order_item——05 的 BM25 只有 0.65 分排第 9，纯词面永远进不来。
    "买过", "买了", "购买过", "下单",
)

# 主表语义判定：先问"这条题是不是算数题"，再决定主体是事实表还是维表。
# 这比给 BM25 加权的 rerank 便宜（微秒级）、可解释、可单测。
def _topic_fact(question, names):
    """问句明确指向的业务事实表（退款→退款表、支付→支付表…），没有则 None。

    只在"业务对象词"命中时返回，不做模糊匹配——这是主表判定的最高优先级
    信号（仅次于人工术语表），因为它直接对应"答案字段在哪张表"。
    """
    q = str(question or "").lower()
    if not q:
        return None
    facts = [n for n in names if _is_fact(n)]
    for words, keys in _FACT_TOPIC_HINTS:
        if any(w in q for w in words):
            for n in facts:
                if any(k in n.lower() for k in keys):
                    return n
    return None


def _primary_hint(question, names, glossary_hits=None):
    """返回建议主表名（可能为 None，表示沿用 BM25 第一）。

    **术语命中优先**：glossary 是人工维护的口径表，它指明"这个问题该用哪张表"，
    比关键词规则可靠。实测反例（2026-11-22）：
      「平均客单价是多少」glossary 命中客单价 → 04_fact_order，
        但关键词规则看到"价"就改判 05_fact_order_item（错）
      「退货率最高的商品」glossary → 08_fact_refund + 03_dim_product，
        关键词规则改判 05_fact_order_item（错）
      「哪个分类的商品卖得最好」期望 01_dim_category（按分类看），
        关键词规则看到"卖得最好"改判明细表（错）
    所以只要 glossary 命中，就尊重它给的第一张表。

    规则（按优先级）：
      0. 业务对象明确（退款/支付/发货/评价/状态日志）→ 对应事实表；
      1. glossary 命中 → 用它给的第一张表；
      2. 商品属性题 → 商品维表；
      3. 纯清单题 → 维表；
      4. 出现量词/金额词 → 事实表（明细优先）；
      5. 都不满足 → None（保持 BM25 结论）。
    """
    q = str(question or "").lower()
    facts = [n for n in names if _is_fact(n)]
    dims = [n for n in names if _is_dim(n)]
    if not facts:
        return None
    # 业务对象明确的题（退款/支付/发货/评价/状态日志）：主体就是那张事实表。
    # 这是最强信号——答案字段就在这张表里，必须排在维表/术语表之前。
    # 实测：「各分类的退款金额」含「分类」会命中术语表→01_dim_category，
    # 模型就沿分类树做递归 CTE，反而绕开 08_fact_refund.refund_amount。
    topic = _topic_fact(question, names)
    if topic:
        return topic
    # 术语表：人工维护的口径表，指明"这个问题该用哪张表"。
    for h in (glossary_hits or []):
        for t in (h.get("tables") or []):
            if t in names:
                return t
    wants_calc = any(w in q for w in _METRIC_WORDS)
    # 商品属性题（库存/上架/售价）主体是**商品表本身**，不是分类表、
    # 也不能被"数量"类词拽到事实表。实测：「库存小于100的商品」
    # BM25 正确选 03_dim_product，若无脑取 dims[0] 会选中 01_dim_category（错）。
    product_attr = any(w in q for w in _PRODUCT_ATTR_WORDS)
    if product_attr and not any(w in q for w in ("卖", "订单", "购买")):
        prod = [n for n in dims if "product" in n] or dims
        return prod[0] if prod else None
    dim_only = any(w in q for w in _DIM_ONLY_WORDS) and not wants_calc
    if dim_only:
        prod = [n for n in dims if "product" in n] or dims
        return prod[0] if prod else None
    if not wants_calc:
        return None
    # 明细事实表优先（能按商品维度切），没有则退回任意事实表
    items = [n for n in facts if "item" in n]
    return (items or facts)[0]


def _primary_is_reasonable(question, bm_top, hint):
    """主表判定该不该覆盖 BM25 的第一名？

    教训（2026-11-22）：我一开始无条件用 hint 覆盖，把 BM25 本来对的 3 题改坏了
    （「销售额最高的前5个商品」→ 从明细表改成订单表；
      「退款金额最多的订单」→ 从退款表改成明细表；
      「哪个分类的商品卖得最好」→ 从分类表改成明细表）。

    判定原则：**hint 只用来纠正"算数题却选了维表"这一种错**，
    即 hint 是事实表而 BM25 第一名是维表（问题的答案字段在事实表里，
    维表根本没有金额/数量列）。
    其余情况（BM25 已选事实表、或 hint 也是维表）一律尊重 BM25。
    """
    if not hint or not bm_top or hint == bm_top:
        return False
    return _is_fact(hint) and _is_dim(bm_top)


def _fact_targets(question, names):
    """问句涉及的**事实表**（按具体度排序），只用于召回，不参与排序。

    为什么要"只召回不排序"：BM25 的排序是词面相关性，虽然会把维表排前，
    但至少不会把"发货表"排到"退款表"前面。程序要补的是"缺表"，
    不是替 BM25 重排——重排需要真正的语义模型，规则做不到。
    """
    q = str(question or "").lower()
    facts = [n for n in names if _is_fact(n)]
    if not facts:
        return []
    if any(w in q for w in _DIM_ONLY_WORDS) and not any(w in q for w in _METRIC_WORDS):
        return []          # 纯清单题不塞事实表

    out = []

    def _add(pred):
        for n in facts:
            if n not in out and pred(n.lower()):
                out.append(n)

    # 业务对象词 → 对应事实表（具体度高的先补）
    topic = _topic_fact(question, facts)
    if topic:
        out.append(topic)
    # 算数题：订单表是订单级金额的来源，明细表是行金额/数量的来源。
    # 订单表优先（paid_amount 在它上面）；明细表通常已被 BM25 排进前列。
    if any(w in q for w in _ORDER_FACT_WORDS):
        # 必须精确到"订单表"本身：10_fact_order_status_log 也含 order，
        # 但它不是金额来源，补进来只会干扰选表。
        _add(lambda n: n.endswith("_fact_order") or n == "fact_order")
        _add(lambda n: "fact_order_item" in n)
    return out


def _with_fk(picked, relations, max_tables, scores):
    """补外键目标表，超预算时丢分低的普通表（外键表受保护）。

    为什么要有：模型看到 child 表却看不到 parent 表，就会自己编 JOIN
    或把 parent 的列写进 WHERE（1054）。补全后 `_keep_connected` 再保证连通。
    """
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
                    # 超预算：丢掉分最低的普通表（不动主表/外键表）
                    cand = [x for x in picked if x != n and x not in parent_tables(relations)]
                    if not cand:
                        continue
                    drop = min(cand, key=lambda x: scores.get(x, 0.0))
                    if scores.get(parent, 0.0) > scores.get(drop, 0.0):
                        picked.remove(drop)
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
    kept = [n for n in picked if n in seen]
    # 2026-11-24：主表在 JOIN 图上**完全孤立**（没有任何一条边）时，连通性无从判断，
    # 此时裁剪没有依据，一剪就只剩主表自己。实测「订单 SO202601050001 什么状态」：
    # 主表被判成 product_status_log（商品状态日志，与谁都没有 FK），其余 4 张全被剪掉，
    # 模型手里只有一张查不到订单状态的日志表。之前靠 RAG 补表绕过裁剪兜住，
    # 但补表同时会往别的题里塞噪声（见 eval_supplement_ab）。根因在这里，就该在这里修。
    if not edges.get(primary):
        return picked
    # 2026-11-24：主表判错时这里会把整组候选剪成一张。实测「最近一个月一共有多少订单」
    # 主表被判成 01_dim_category（6.38 分 vs 订单表 3.27），到 04_fact_order 的链要经
    # 明细表/商品表，而它们没入选 → 链断 → 其余 5 张全被剪掉，模型手里只剩一张无关维表。
    # 只在"主表是维表且剪后不足 2 张"时回退：宁可多给两张，也别只剩一张。
    if len(kept) < 2 and len(picked) >= 2 and _is_dim(primary):
        return picked
    return kept


def fk_col_for(table):
    """目标表上的主键列名：03_dim_product → product_id。"""
    m = _TABLE_RE.match(table)
    return (m.group(1) + "_id") if m else ""


def select_tables(question, index):
    """契约阶段 a 的公开函数：question + _index.json → 表名列表（≤3 + 外键）。"""
    return select_tables_detail(question, index)["tables"]
