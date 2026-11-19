# -*- coding: utf-8 -*-
"""阶段 b：把选中的 1~3 张表拼成 SQL 生成 prompt（不含全库 schema）。

硬约束（contract 第 8 节 + Lead 实测）：prompt < 2000 字符。
8843 字符的 schema 在 num_ctx=4096 下会被截断 65%，模型随即编造列名 ——
所以「切分」不是性能优化，是正确性修复。

策略（按优先级依次降级，保证硬上限）：
  1. 只读选中表的 .md（catalog 单表文档），按 BM25 得分顺序装；
  2. 放不下就降级为紧凑渲染（丢掉「取值」列）；
  3. 还放不下就丢弃该表（至少保留 1 张，且 JOIN 提示会自动收紧到剩余表）；
  4. 最后硬截断兜底。
"""
import os
import re

MAX_PROMPT_CHARS = 2000   # 硬上限，contract 第 8 节
DOC_BUDGET = 1400         # 表结构正文预算（指令 + 头部约 550 字符）

INSTRUCTION = """把中文问题翻译成**一条** MySQL SELECT 语句。规则：
1. 只输出 SQL，不要解释、不要 markdown。
2. 只能用下面列出的表和字段，禁止编造列名或表名。
3. 表名带库名前缀，如 §db§.§表名§。
4. WHERE 取值**照抄**「取值」列的候选（alipay / completed / 深圳），
   不许把问题里的中文翻译成你以为的词；取值列没有就不写该条件。
5. 多表 JOIN **只能**用下面「表间关系」给出的条件，不许自己猜 ON。
6. 金额用 SUM()，去重计数 COUNT(DISTINCT …)，比率 ROUND(a*1.0/b,4)。
7. 时间过滤用 order_time / pay_time 等 DATETIME 字段。
8. 必须写 LIMIT，不超过 {max_rows}。
9. **GROUP BY 的列必须出现在 SELECT 里**。问「各 X」时，
   SELECT 要带上 X 那一列 + 聚合值，否则用户看不出分组依据。
   反例：SELECT COUNT(*) ... GROUP BY brand  ← 只有数字，没有品牌名，错。
   正例：SELECT brand, COUNT(*) ... GROUP BY brand
10. 问题里的词在多张表都有同义字段时（如「渠道」在订单表叫 channel、
    在支付表叫 pay_channel），**按问题的完整语义选表**：
    - 「支付/付款渠道」→ 支付表的 pay_channel
    - 「下单渠道/来源/平台」→ 订单表的 channel
    - 只说了「渠道」没限定 → 优先订单表的 channel（下单渠道更常用）
11. 不要 JOIN 与问题无关的表。问「各渠道订单数」只需要订单表，
    不要为了"看起来更全面"去 JOIN 商品表或客户表。

"""

CONTRACT_LINE = """输出：第一行只写 SQL（多行用单空格连接成一行）。
若问题与这些表完全无关（天气、闲聊、增删改），只输出一行：NO_SQL
"""

# 预算极紧时用的精简规则头。规则可以少给，表结构不能不给——
# 模型看不见表只会瞎编表名/列名，那比少几条约束更糟（实测：header 1085 字符，
# 预算 900 时表格一个字符都放不进去，prompt 里只剩规则，模型只能凭空编）。
COMPACT_INSTRUCTION = """把中文问题翻译成**一条** MySQL SELECT 语句。
1. 只输出 SQL，不要解释、不要 markdown。
2. 只能用下面列出的表和字段，禁止编造列名或表名。
3. 表名带库名前缀，如 §db§.§表名§。
4. 多表 JOIN 只能用「表间关系」给出的条件，不许自己猜 ON。
5. 必须写 LIMIT，不超过 {max_rows}。
"""


def read_table_md(catalog_dir, db, table):
    p = os.path.join(catalog_dir, db, table + ".md")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


# 紧凑渲染时「取值」列保留的最大字符数：枚举值必须留，
# 否则模型会把 pay_channel='alipay' 写成 '支付宝'——执行不报错、结果恒为 0，
# 静默错误比报错危险得多（实测踩过）。
_ENUM_KEEP = 44


def compact_md(md):
    """紧凑渲染：保留标题/主键/外键 + 字段/类型/说明/取值（取值截断到 _ENUM_KEEP）。"""
    out = []
    for ln in md.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("|") and set(s) <= set("|-: "):
            continue
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if not cells or cells[0] == "字段":
                continue
            cells = [c for c in cells if c]
            if len(cells) >= 4 and cells[3]:
                enum = cells[3]
                if len(enum) > _ENUM_KEEP:
                    enum = enum[:_ENUM_KEEP] + "…"
                out.append("%s %s %s [%s]" % (cells[0], cells[1], cells[2], enum))
            elif len(cells) >= 3:
                out.append("%s %s %s" % (cells[0], cells[1], cells[2]))
            else:
                out.append(" ".join(cells))
            continue
        out.append(s)
    return "\n".join(out)


def _header(question, db, max_rows, glossary_hits, join_hints, compact=False):
    if compact:
        parts = [COMPACT_INSTRUCTION.format(max_rows=max_rows).replace("§", chr(96))]
    else:
        parts = [INSTRUCTION.format(max_rows=max_rows).replace("§", chr(96))]
    parts += ["数据库：%s\n" % (db or "<db>"),
              "问题：%s\n\n" % (question or "").strip()]
    gl = glossary_hits or []
    if gl:
        parts.append("业务术语提示：\n")
        for h in gl:
            parts.append("- %s：用 %s，参考口径 %s\n"
                         % (h.get("term"), "、".join(h.get("tables") or []),
                            h.get("formula") or "按字段语义自选"))
        parts.append("\n")
    jh = join_hints or []
    if jh:
        parts.append("表间关系（JOIN 条件，只能照抄）：\n")
        for h in jh:
            parts.append("- %s\n" % h)
        parts.append("\n")
    parts.append("表结构（第一个是「主表」，问题的主体就是它；后面是 JOIN 需要的辅助表）：\n")
    return "".join(parts)


def build_prompt(question, selected_tables_md, catalog_dir=None, db=None,
                 max_rows=100, max_chars=MAX_PROMPT_CHARS,
                 glossary_hits=None, join_hints=None):
    """拼 SQL 生成 prompt。

    selected_tables_md: [(表名, md 文本), …]，顺序即优先级（BM25 得分降序）。
    catalog_dir/db 给了的话，md 为空时自己从 catalog 读。
    join_hints: ["05_fact_order_item.order_id = 04_fact_order.order_id", …]
    返回 (prompt 文本, meta dict)

    为什么用「子集枚举」而不是「顺序塞到塞不下为止」：
      顺序塞会把 JOIN 链上的桥接表挤掉，模型看不见 ON 条件的另一端，
      就会凭空编 JOIN 关系（实测：编出 order_id = customer_id 这种错关系，
      执行不报错、结果全错 —— 静默错误比报错危险）。
    表数 ≤ 4，子集最多 16 个，枚举成本可忽略。
    选取顺序：表数多者优先 → JOIN 断边少者优先 → 优先级高者优先。
    """
    items = []
    for name, md in (selected_tables_md or []):
        if not md and catalog_dir and db:
            md = read_table_md(catalog_dir, db, name)
        if md:
            items.append((name, md))

    names = [n for n, _ in items]
    if not names:
        prompt, meta = _try_fit(question, db, max_rows, glossary_hits, join_hints,
                                [], {}, max_chars, truncate=True)
        meta["tables_dropped"] = []
        return prompt, meta

    full = dict(items)
    compact = {n: compact_md(md) for n, md in items}
    rank = {n: i for i, n in enumerate(names)}

    # 先全保真、再紧凑：同一子集先试高保真
    for table_map, mode in ((full, "full"), (compact, "compact")):
        for subset in _subsets(names, join_hints, rank):
            plan = _try_fit(question, db, max_rows, glossary_hits, join_hints,
                            subset, table_map, max_chars)
            if plan is not None:
                prompt, meta = plan
                meta["tables_dropped"] = [n for n in names if n not in subset]
                meta["render_mode"] = mode
                return prompt, meta

    # 兜底：只放第一张表，硬截断。若规则头太长把主表挤没了，换精简规则头重试——
    # 宁可少几条规则，也必须让模型看见主表字段。
    prompt, meta = _try_fit(question, db, max_rows, glossary_hits, join_hints,
                            names[:1], compact, max_chars, truncate=True)
    if names[0] not in prompt:
        prompt2, meta2 = _try_fit(question, db, max_rows, glossary_hits, join_hints,
                                  names[:1], compact, max_chars, truncate=True,
                                  compact_header=True)
        if names[0] in prompt2:
            prompt, meta = prompt2, meta2
            meta["render_mode"] = "compact+truncate+shortheader"
            meta["tables_dropped"] = names[1:]
            return prompt, meta
    meta["tables_dropped"] = names[1:]
    meta["render_mode"] = "compact+truncate"
    return prompt, meta


def _subsets(names, join_hints, rank):
    """按「表数多 → 断边少 → 优先级高」枚举子集；先返回全集。

    主表（names[0]）是问题主体，**任何子集都必须包含它**。
    早期版本允许丢掉主表，实测踩过坑：预算紧张时为多塞两张辅助表，
    把 09_fact_review 挤出了 prompt，模型看不见 rating 字段，
    只能拿 03_dim_product 硬凑 SQL → 1054 → 纠错时回 NO_SQL → 误报「问题无关」。
    """
    import itertools

    edges = _edges(join_hints or [])
    primary, rest = names[0], names[1:]
    combos = []
    for size in range(len(names), 0, -1):
        bucket = []
        # 主表必选，只枚举辅助表组合，因此 size 从 1 起算
        for extra in itertools.combinations(rest, size - 1):
            subset = (primary,) + extra
            s = set(subset)
            # 断边数：原本该连、但有一端被丢掉的边
            broken = sum(1 for a, b in edges if (a in s) != (b in s))
            orphan = 0
            if len(s) > 1:
                # 子集内部连通性：与主表不连通的分支算孤儿
                seen = {primary}
                stack = list(seen)
                while stack:
                    cur = stack.pop()
                    for a, b in edges:
                        for u, v in ((a, b), (b, a)):
                            if u == cur and v in s and v not in seen:
                                seen.add(v)
                                stack.append(v)
                orphan = len(s) - len(seen)
            bucket.append(((broken, orphan, sum(rank[n] for n in subset)), subset))
        bucket.sort(key=lambda x: x[0])
        combos.extend(subset for _score, subset in bucket)
    return combos


def _edges(hints):
    out = []
    for h in hints:
        parts = re.findall(r"[0-9]{2}_[a-z_]+\.[a-z_]+", h)
        if len(parts) == 2:
            out.append((parts[0].split(".")[0], parts[1].split(".")[0]))
    return out


def _try_fit(question, db, max_rows, glossary_hits, join_hints, names, table_map,
             max_chars, truncate=False, compact_header=False):
    """在给定表集合下尝试拼装；放得下返回 (prompt, meta)，放不下返回 None。"""
    kept = list(names)

    # JOIN 提示收紧到真正进 prompt 的表：模型绝不能 JOIN 看不见的表
    hints = _filter_hints(join_hints or [], set(kept))
    header = _header(question, db, max_rows, glossary_hits, hints,
                     compact=compact_header)
    tail = CONTRACT_LINE
    room = max_chars - len(tail) - len(header)
    if room <= 60 and not truncate:
        return None

    blocks = []
    compacted = []
    for idx, n in enumerate(kept):
        block = table_map.get(n, "")
        # 第一张是主表，显式标注。实测：不标的时候模型会把明细表当主体，
        # 生成「SELECT COUNT(*) ... GROUP BY brand」这种看不出分组依据的错 SQL。
        if idx == 0:
            block = "【主表 — 问题主体】\n" + block
        if len(block) > room:
            block = compact_md(block)
            compacted.append(n)
        if len(block) > room:
            if not truncate:
                return None
            block = block[:max(room - 3, 0)] + "…"
        blocks.append(block)
        room -= len(block) + 2

    prompt = header + "\n\n".join(blocks) + "\n\n" + tail
    if len(prompt) > max_chars:
        if not truncate:
            return None
        prompt = prompt[:max_chars - 3] + "…"

    meta = {
        "prompt_chars": len(prompt),
        "tables_in_prompt": len(blocks),
        "tables_kept": kept,
        "tables_compact": sorted(set(compacted)),
        "tables_dropped": [],
        "join_hints_used": hints,
    }
    return prompt, meta


def _filter_hints(hints, kept_set):
    """只保留两端都在 kept_set 里的 JOIN 提示。"""
    out = []
    for h in hints:
        tabs = set(x.split(".")[0] for x in re.findall(r"[0-9]{2}_[a-z_]+\.[a-z_]+", h))
        if len(tabs) == 2 and tabs <= kept_set:
            out.append(h)
    return out
