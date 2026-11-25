# -*- coding: utf-8 -*-
"""主表驱动的候选重调（candidate re-pick）。

为什么不是"按跳数重排"
----------------------
已验证过（`tests/eval_primary_repick_proto.py`）：主表定下来后按 JOIN 跳数
衰减重排，85 题上与现仲裁**完全一致**，一张表都没换掉。原因是
`selector._keep_connected` 早就以主表为起点做过连通性裁剪，候选本来就是
1~2 跳近邻（平均跳数 1.27、断链 0）——跳数这个维度已经饱和，再排一次纯属多余。

真正的噪声来源是另外两条与"问题问什么"无关的路径：
  1) BM25 词面分虚高：长 .md 的表（分类表）靠词多拿到高分；
  2) 外键补全：主表有 customer_id 就把客户表拉进来，问题里根本没问客户。

所以这里的判据是**"问题需要什么 → 这张表有没有对应的列"**，用 catalog 里
现成的中文列说明当词典（`| order_time | DATETIME | 下单时间 | |`），
不引入任何新的人工词表。

三条安全规则（宁可少给，不可给错）
----------------------------------
1. **判不出就不剪**：若除主表外没有任何表命中问题词，说明这次没读懂问题
   （典型：省略句「上个月呢」），直接返回原候选，不动一刀。
2. **桥表保护**：两张保留表之间的 JOIN 中间表即使自身零命中也要留下，
   否则模型会自己编一个 JOIN 条件（静默错误的源头）。
3. **不抢排序权**：保留表沿用原 BM25 顺序，只做"摘除 + 空位回填"，
   主表仍固定第一。改排序的风险在 `selector.py:238-245` 已记录过（+70 分旧坑）。

用法（通常由评测脚本调用，不直接接入 plugin.py）：
    from plugins.nl2s import repick
    out = repick.repick(question, detail, index, relations, max_tables=6)
"""
import re

# 只保留 2 字以上的中文词元 + 英文/数字整词。
# 单字必须排除：「额」「量」「价」这种单字几乎能命中每一张有金额/数量列的表，
# 一放开就等于不剪（实测：单字匹配下噪声数一张都降不下来）。
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_ASCII = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{1,}")
# 列说明里的噪声词：这些词出现在说明里不代表"问题问了它"
_STOP = {
    "自关联", "是否", "编号", "名称", "内容", "备注", "说明", "单位", "类型",
    "主键", "外键", "默认", "必填", "可空", "格式",
}

_COL_ROW = re.compile(r"^\|\s*([A-Za-z_][A-Za-z0-9_]*)\s*\|([^|]*)\|([^|]*)\|")
# 实体疑问词：问的是"哪个东西"，答案要名字列，而名字列只在维表上。
# 这是封闭的疑问词类（什么/哪些/谁…），不是业务词表，写进来不会随业务膨胀。
_ENTITY_Q = ("什么", "哪些", "哪个", "哪几", "谁", "几种", "几个")


def column_texts(table):
    """从表条目的 `_md` 里抠出 [(列名, 说明文本)]。

    用列说明而不是列名做匹配：catalog 的说明是中文（"下单时间"），
    列名是英文（order_time），中文问题只能和中文说明对上。
    """
    md = str((table or {}).get("_md") or "")
    out = []
    for ln in md.splitlines():
        m = _COL_ROW.match(ln.strip())
        if not m:
            continue
        col, _typ, desc = m.group(1), m.group(2), m.group(3)
        if col == "字段":
            continue
        out.append((col, str(desc or "").strip()))
    return out


def question_terms(question):
    """问题词元：中文 2-gram（含 3~4 字整词）+ 英文整词，不含单字。"""
    q = str(question or "").lower()
    terms = set()
    for run in _CJK_RUN.findall(q):
        if len(run) == 1:
            continue
        terms.update(run[i:i + 2] for i in range(len(run) - 1))
    for w in _ASCII.findall(q):
        terms.add(w)
    return terms


def table_need(table, terms):
    """这张表对问题提供了多少种字段。返回 (命中种类数, 命中词列表)。

    统计的是**种类数**而不是次数：一张表把「订单」写在 3 个列说明里，
    也只算 1 种需求——避免宽表靠列多刷分（分类表词多分高就是同一个毛病）。
    """
    if not terms:
        return 0, []
    text = " ".join([
        str((table or {}).get("name") or ""),
        str((table or {}).get("zh_desc") or ""),
        " ".join(str(k) for k in ((table or {}).get("keywords") or [])),
        " ".join("%s %s" % (c, d) for c, d in column_texts(table)),
    ]).lower()
    hit = []
    for t in terms:
        if t in _STOP:
            continue
        if t in text:
            hit.append(t)
    return len(hit), sorted(hit)


def _adj(relations):
    adj = {}
    for child, parents in (relations or {}).items():
        for parent, _col in parents:
            adj.setdefault(child, set()).add(parent)
            adj.setdefault(parent, set()).add(child)
    return adj


def _path_nodes(adj, src, dst):
    """src→dst 的最短路径上的节点（不含 src，含 dst）。不可达返回空。"""
    if src == dst:
        return []
    prev = {src: None}
    frontier = [src]
    while frontier:
        nxt = []
        for cur in frontier:
            for nb in adj.get(cur, ()):
                if nb in prev:
                    continue
                prev[nb] = cur
                if nb == dst:
                    out, node = [], nb
                    while node is not None and node != src:
                        out.append(node)
                        node = prev[node]
                    return out
                nxt.append(nb)
        frontier = nxt
    return []


def bridge_nodes(relations, primary, keep):
    """keep 里每张表回到 primary 的路径中间节点（桥表）。"""
    adj = _adj(relations)
    out = set()
    for t in keep:
        out.update(_path_nodes(adj, primary, t))
    return out


def _connected(relations, primary, table):
    return table == primary or bool(_path_nodes(_adj(relations), primary, table))


def _is_dim(name):
    return "dim" in str(name or "")


def repick(question, detail, index, relations, max_tables=6, mode="dim",
           refill=False, abstain_no_hit=True):
    """按"问题需要哪些字段"重调候选。返回新 detail（不改原对象）。

    mode 决定"允许剪谁"——这是实测校准出来的三档，越往下越保守：
      prune       剪所有零命中表（含 BM25 top-k）  —— 噪声 3.91→2.49，
                  但 GT 命中 80→71 掉 10 题，不可用：BM25 高分表往往靠
                  "最近/产品"这类**说明里没写的语义**入选，列名匹配看不见它。
      structural  只剪结构性补进来的表（外键补全/事实强召回/RAG 补表），
                  BM25 top-k 一律不动 —— 这部分噪声和问题问什么确实无关。
      dim         只剪零命中的**维表**（`*_dim_*`）——维表是字典，
                  问题没提到它的主语就只会白占名额；事实表带度量，不动。

    refill: 剪出的空位是否回填"有命中但没入选"的表。默认关：
            实测回填常塞进 07_fact_shipment 这类"沾边但没人问"的表，
            噪声没降多少反而多一层不确定性——宁缺勿滥。
    """
    detail = dict(detail or {})
    picked = [str(t) for t in (detail.get("tables") or [])]
    primary = detail.get("primary") or (picked[0] if picked else None)
    # 回退路径也要保证"主表排第一"——顺序是给模型的强信号（selector.py:306-310）。
    norm = ([primary] + [n for n in picked if n != primary]
            if primary in picked else list(picked))
    base = {"tables": norm, "primary": primary,
            "repick": {"mode": mode, "dropped": [], "refilled": [],
                       "kept_need": {}, "abstain": ""}}
    if not picked or not index or primary not in picked:
        base["repick"]["abstain"] = "no-primary"
        return base

    by_name = {str(t.get("name") or ""): t for t in (index.get("tables") or [])}
    terms = question_terms(question)
    need, hits = {}, {}
    for n in picked:
        need[n], hits[n] = table_need(by_name.get(n), terms)

    # 规则 1：判不出就不剪（省略句/纯指代问题，词元一个都对不上）
    if not any(v > 0 for n, v in need.items() if n != primary):
        if abstain_no_hit:
            base["repick"]["abstain"] = "no-term-hit"
            return base
        # 收窄版：只有"整张候选表都没命中"才算真没读懂（如「工单量是多少」——
        # 库里根本没有工单这个概念）。
        if not any(v > 0 for v in need.values()):
            base["repick"]["abstain"] = "no-term-hit"
            return base

    # 锚点：主表自己零命中时（BM25 把维表顶成主表，如「多少订单」选了分类表），
    # 说明主表判错了，但它仍是"给模型的第一张表"——这里**不剪主表**，
    # 只是不能用它当裁剪基准（否则从分类表出发谁都不连通，等于没法剪）。
    anchor = primary if need.get(primary, 0) > 0 else max(
        need, key=lambda n: (need.get(n, 0), -picked.index(n)))

    keep0 = [n for n in picked if n == anchor or need.get(n, 0) > 0]
    keep = [n for n in picked if n in set(keep0) | bridge_nodes(relations, anchor, keep0)]
    dropped = [n for n in picked if n not in keep]

    # 按 mode 把"剪谁"收窄：BM25 top-k 是词面证据选出来的，剪它风险最高
    if mode in ("structural", "dim", "dim1", "dimall"):
        struct = set(detail.get("fk_added") or []) | set(detail.get("fact_recalled") or [])
        struct |= set(detail.get("supplement_added") or [])
        for n in list(dropped):
            if mode == "structural":
                keep_it = n not in struct
            else:                       # dim / dim1 / dimall：只在维表上动刀
                keep_it = (not _is_dim(n)) or need.get(n, 0) > 0
            if keep_it:
                keep.append(n)
                dropped.remove(n)

        # 实体疑问句保护：问"什么/哪些/谁"时答案要名字，名字列只在维表上。
        # 实测「订单 3002 里都买了些什么」——问题没有"商品"字样，列名匹配
        # 看不见"买了些什么=商品名称"，剪掉商品维表会让答案退化成 product_id。
        if mode in ("dim1", "dimall") and any(w in str(question or "") for w in _ENTITY_Q):
            zero_dims = [n for n in dropped if _is_dim(n)]
            if mode == "dimall":
                back = zero_dims
            else:                       # 只保 BM25 序最靠前的一张（代价最小）
                back = [n for n in picked if n in zero_dims][:1]
            for n in back:
                keep.append(n)
                dropped.remove(n)

    # 断链即剪（任何类型，放在维表规则之后才不会被"事实表不动"加回来）：
    # 与锚点没有任何 JOIN 路径、自身又零命中的表，留下的唯一后果是诱导模型
    # 自己编一个联表条件（静默错误的源头）。实测：`product_event_log` 在
    # 关系图上孤立，却常年占着订单题的一个名额。
    for n in list(picked):
        if n in dropped or n == anchor or need.get(n, 0) > 0:
            continue
        if relations and not _connected(relations, anchor, n):
            keep.remove(n)
            dropped.append(n)

    # 空位回填：从候选池里找"有需求命中 + 与主表连通"但没入选的表。
    # 这一步是"重调"和"只剪不补"的区别——剪掉噪声腾出的名额给真正相关的表。
    refilled = []
    pool = [n for n, s in (detail.get("scores") or {}).items()
            if s > 0 and n not in keep and refill]
    pool.sort(key=lambda n: (-need.get(n, 0) if n in need else -table_need(by_name.get(n), terms)[0],
                             -float((detail.get("scores") or {}).get(n, 0.0))))
    for n in pool:
        if len(keep) >= max_tables:
            break
        if n not in by_name:
            continue
        nd = need.get(n)
        if nd is None:
            nd = table_need(by_name.get(n), terms)[0]
        if nd <= 0 or not _connected(relations, primary, n):
            continue
        keep.append(n)
        refilled.append(n)

    # 规则 2 兜底：允许剪成单表（「多少订单」本来只需要订单表），
    # 但不允许剪到"只剩一张自己也说不清为什么要它"的表——那正是旧 bug
    # 的形态（维表当主表 → 其余全被剪掉）。此时退回原候选。
    if not keep or (len(keep) == 1 and need.get(keep[0], 0) <= 0):
        base["repick"]["abstain"] = "too-few"
        return base

    # 排序：主表若留下就固定第一（顺序是给模型的强信号）；主表被剪掉时由
    # 最有需求支撑的表领衔——否则"被剪掉的表"还挂在第一位，等于给了错的信号。
    leader = primary if primary in keep else max(
        [n for n in keep] or [None], key=lambda n: (need.get(n, 0), -picked.index(n)))
    ordered = [leader] + [n for n in picked if n in keep and n != leader]
    ordered += [n for n in refilled if n not in ordered]
    if not ordered:
        base["repick"]["abstain"] = "too-few"
        return base

    moved_from = primary if leader and leader != primary else ""
    if leader:
        base["primary"] = leader
    base["tables"] = ordered[:max_tables]
    base["repick"] = {"mode": mode, "dropped": dropped, "refilled": refilled,
                      "primary_moved_from": moved_from,
                      "kept_need": {n: need.get(n, 0) for n in base["tables"]},
                      "hits": {n: hits.get(n, []) for n in base["tables"]},
                      "abstain": ""}
    return base
