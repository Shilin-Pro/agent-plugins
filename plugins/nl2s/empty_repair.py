# -*- coding: utf-8 -*-
"""空结果修复回路（borrowed: Dify V3 实体探测 × WrenAI 值画像，收窄版）。

解决什么问题
----------------
SQL 语法对、列名对、执行成功，但 WHERE 里的字面量在库里匹配不上：
    「iPhone 卖了多少件」库里实际是「Apple iPhone 15 128G 蓝色」
以前这种情况直接把 0 行交给上层总结，用户看到「没查到」就结束——
但 Dify 实验台 V3 的 ReAct 回路证明这类问法是可修复的（5 个模糊问法全命中）。

为什么不是完整 ReAct
----------------
开放循环（模型自主决定下一步）与本项目「两跳封顶」的护城河冲突：
跳数、费用、延迟全部不可控（ARCHITECTURE-REVIEW 3.4 负向清单）。
空结果是一个**窄场景**，用收窄的流水线就够：

  第 1 跳  确定性值画像（0 LLM）
      从 SQL 的 WHERE 抠出字符串字面量 → 解析它比较的列 →
      取该列的真实候选值（catalog「取值」列样本 + SELECT DISTINCT 实查）→
      规范化后做包含匹配 → **唯一命中就直接改写字面量再执行**。
      这一步等价于 Dify V3 的「LLM3 实体探测 + 查库」，但我们不调 LLM。
  第 2 跳  LLM 重写兜底（≤1 次）
      确定性匹配不出来（多候选歧义 / 样本里没有）才把
      「问题 + 原 SQL + 同一份表结构 prompt」给模型重写一次，
      重新过 guard 再执行。prompt 复用生成阶段的同一份内容，**零新增隐私面**。

都不行就原样返回空结果——空有三种可能（真没数据 / 问法不一致 / 条件过严），
第 1 跳能区分前两种，区分不了才动用 LLM，真没数据时一次 LLM 都不花。

隐私边界
----------------
- DISTINCT 实查与改写只针对**非 PII 列**（本地列名规则，与 orchestrator/pii.py
  同规则子集，避免插件层反向 import 编排层）；
- PII 列（姓名/手机号等）上的字面量：不探测、不重写、不进 LLM prompt——
  「某个具体客户查不到」不该被修复成「猜测的某个客户」；
- LLM 兜底复用生成阶段的同一份 prompt（含 catalog 取值样本，与首次生成
  上云的内容完全一致），不额外带任何查询结果数据。

成本上限
----------------
每次查询最多 3 次 DISTINCT 探测 + 0~1 次 LLM 重写；全部走原 timeout_s 预算。
"""
import os
import re
import time

from . import columns as colmod
from . import guard
from . import db as dbmod

# 每次查询的探测上限（ DISTINCT 次数 / 参与改写的字面量数）
MAX_PROBES = 3
MAX_REWRITE_LITERALS = 3
DISTINCT_CAP = 200

# ---------------------------------------------------------------- PII（与 orchestrator/pii.py 同规则子集，勿跨层 import）
_PII_RX = re.compile(
    r"(phone|mobile|^tel$|_tel$|telephone|contact_?no|手机|电话|联系方式"
    r"|id_?card|id_?no|identity|身份证|证件号|护照"
    r"|e-?mail|邮箱"
    r"|address|addr|收货地址|详细地址|家庭住址|^地址$|_地址"
    r"|bank_?card|card_?no|account_?no|银行卡|卡号|开户行|银行账号"
    r"|password|passwd|secret|token|密码|口令"
    r"|customer_?name|user_?name|real_?name|contact_?name|receiver|consignee"
    r"|客户姓名|客户名|用户名|联系人|收件人|收货人|真实姓名)", re.I)
_NOT_PII_RX = re.compile(
    r"(product|goods|item|brand|category|table|file|metric|task|plugin"
    r"|商品名|品牌|类目|分类名)", re.I)


def is_pii_column(col):
    """列名是否命中 PII 规则（与 pii.py 同口径：宁可少认，不误伤）。"""
    name = str(col or "")
    if not name or _NOT_PII_RX.search(name):
        return False
    return bool(_PII_RX.search(name))


# ---------------------------------------------------------------- 字面量抽取
# 匹配 `别名.列 = '值'` / `列 = '值'` / `` `列` = '值' `` / `列 LIKE '%值%'`
_PAIR_RX = re.compile(
    r"(?:([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)?`?([A-Za-z_][A-Za-z0-9_]*)`?"
    r"\s*(=|like)\s*'([^']*)'", re.I)
# 时间/数字字面量不可「模糊改写」：时间格式错了是另一类问题，数字比较没有同义词
_DATE_RX = re.compile(r"^\d{4}[-/]\d{1,2}(-\d{1,2})?$")
_NUM_RX = re.compile(r"^-?\d+(\.\d+)?%?$")


def literal_pairs(sql):
    """抽出 SQL 里的 (列, 字面量) 比较对，供值画像匹配。

    返回 [{col, alias, value, full, span}]；只认 `=` / `LIKE`，
    跳过日期、纯数字、空值。CASE WHEN .. THEN 'x' 的 THEN 分支没有
    比较符，天然不会被匹配进来。
    """
    out = []
    for m in _PAIR_RX.finditer(sql or ""):
        alias, col, op, val = m.group(1), m.group(2), m.group(3), m.group(4)
        v = (val or "").strip()
        if not v or len(v) < 2 or len(v) > 64:
            continue
        if _DATE_RX.match(v) or _NUM_RX.match(v):
            continue
        low = (col or "").lower()
        if low in ("select", "from", "where", "and", "or", "not", "is",
                   "null", "in", "between", "then", "else", "end"):
            continue
        out.append({"col": col, "alias": alias, "value": v,
                    # LIKE 的 % 是通配符不是值的一部分，参与值匹配前必须剥掉
                    "term": v.replace("%", ""),
                    "full": m.group(0), "span": (m.start(), m.end()),
                    "op": op.lower()})
    return out


def normalize(s):
    """规范化用于比较：去空白、转小写。中文原样保留。"""
    return re.sub(r"\s+", "", str(s or "")).lower()


def best_match(lit, values):
    """字面量 vs 候选值。

    返回 (kind, payload)：
      ("exact", v)        规范化后完全相等——数据确实存在，空是真没有
      ("fuzzy", v)        包含关系且唯一命中——可以确定性改写
      ("ambiguous", [v])  多个候选都沾边——交给 LLM 或放弃
      ("none", None)      没有任何候选沾边
    """
    nl = normalize(lit)
    if len(nl) < 2:
        return ("none", None)
    for v in values or []:
        if normalize(v) == nl:
            return ("exact", v)
    cands = []
    seen = set()
    for v in values or []:
        nv = normalize(v)
        if not nv:
            continue
        if (nl in nv or nv in nl) and nv != nl:
            key = normalize(v)
            if key not in seen:
                seen.add(key)
                cands.append(v)
    if len(cands) == 1:
        return ("fuzzy", cands[0])
    if len(cands) > 1:
        # 多候选时取「最短包含者」并不安全——宁可交给 LLM 判断
        return ("ambiguous", cands[:3])
    return ("none", None)


# ---------------------------------------------------------------- catalog 取值
_VAL_ROW_RX = re.compile(r"^\|\s*([A-Za-z_][A-Za-z0-9_]*)\s*\|[^|]*\|[^|]*\|([^|]*)\|")


def catalog_samples(catalog_dir, db, table, col, cap=30):
    """从 catalog/<db>/<table>.md 的「取值」列抠样本值（split by /）。"""
    p = os.path.join(catalog_dir, db, table + ".md")
    try:
        with open(p, encoding="utf-8") as f:
            for ln in f:
                m = _VAL_ROW_RX.match(ln.strip())
                if m and m.group(1).lower() == str(col).lower():
                    raw = m.group(2)
                    parts = [x.strip() for x in raw.split("/")]
                    return [x for x in parts if x][:cap]
    except OSError:
        pass
    return []


def list_tables(catalog_dir, db):
    """catalog/<db>/ 下的表名（.md 文件名，去掉关系图文件）。"""
    d = os.path.join(catalog_dir, db)
    try:
        names = os.listdir(d)
    except OSError:
        return []
    out = []
    for n in sorted(names):
        if n.endswith(".md") and not n.startswith("00_"):
            out.append(n[:-3])
    return out


def resolve_column(catalog_dir, db, col, _cache=None):
    """列名 → 所属表（catalog 里第一个含该列的表）。找不到返回 None。"""
    if _cache is None:
        _cache = {}
    key = (db, str(col).lower())
    if key in _cache:
        return _cache[key]
    for t in list_tables(catalog_dir, db):
        if col.lower() in [c.lower() for c in colmod.table_columns(catalog_dir, db, t)]:
            _cache[key] = t
            return t
    _cache[key] = None
    return None


def _quote_ident(x):
    return "`%s`" % str(x).replace("`", "")


def distinct_values(db, table, col, cap=DISTINCT_CAP):
    """实查该列的现值（只读、限量）。标识符来自 catalog，不来自用户输入。"""
    sql = ("SELECT DISTINCT %s AS v FROM %s.%s "
           "WHERE %s IS NOT NULL AND %s <> '' LIMIT %d"
           % (_quote_ident(col), _quote_ident(db), _quote_ident(table),
              _quote_ident(col), _quote_ident(col), int(cap)))
    rows, _cols, err = dbmod.execute(sql, db, cap)
    if err:
        return []
    out = []
    for r in rows:
        v = r.get("v")
        if v is not None and str(v).strip():
            out.append(str(v))
    return out


# ---------------------------------------------------------------- LLM 兜底
def _clean_sql_reply(reply):
    """与 plugin._clean_sql_reply 同逻辑（独立实现避免循环 import）。"""
    s = guard.strip_fences(reply or "")
    low = s.lower()
    idx = min([i for i in (low.find("select"), low.find("with")) if i >= 0] or [-1])
    if idx > 0:
        s = s[idx:]
    return " ".join(s.split()).strip()


EMPTY_SYSTEM = ("你是严谨的 MySQL 分析师。用户的问题是中文，你上一条 SQL 语法正确"
                "但查到 0 行——通常是问法里的词和库里的实际取值不一致。"
                "只输出一条修正后的 SELECT 语句，不解释、不寒暄。")

EMPTY_USER_TMPL = (
    "上面这条 SQL 执行成功但返回 0 行。\n"
    "问题原文：%s\n\n"
    "请对照 prompt 里的「取值」列检查 WHERE 中的字符串条件：\n"
    "1. 问题里的叫法（如「苹果手机」「MacBook」）很可能对应取值列里的全称"
    "（如「Apple iPhone 15 128G 蓝色」「MacBook Air M3 13寸」）；\n"
    "2. 改写时用 LIKE '%%词%%' 或取值列里的准确全称；\n"
    "3. 如果取值列里确实没有相关值，输出 NO_SQL；\n"
    "4. 只改 WHERE 条件，不改 SELECT 聚合和 GROUP BY。必须带 LIMIT。")

COVERAGE_USER_TMPL = (
    "⚠️ 红线检查：上面这条 SQL 里**没有任何实体过滤条件**。\n"
    "问题原文：%s\n\n"
    "问题里提到了具体实体（如某个商品/品牌/客户），但 SQL 的 WHERE 没有对它过滤，"
    "返回的是**全库总数**冒充该实体的数据——这是看似正确的错数字。\n"
    "请对照 prompt 里的「取值」列三选一：\n"
    "1. 取值列里有对应全称 → 补上过滤条件（LIKE 或准确全称）；\n"
    "2. 取值列里完全没有 → 输出 NO_SQL；\n"
    "3. 问题确实是全局统计（如「总共卖了多少件」）或分组统计（GROUP BY）→ "
    "原样输出原 SQL，一字不改。\n"
    "只输出一条 SELECT，必须带 LIMIT。")

# ---------------------------------------------------------------- 可疑全表总数检测
# 问题里的指标/维度/量词噪音：剥掉后剩下的才是「实体词」。
# 维度词（品牌/城市/渠道…）也在噪音里——「各品牌销售额」是合法的 GROUP BY，
# 不该被当成漏了过滤条件。
_Q_NOISE_RX = re.compile(
    # 与 metrics._LEFTOVER_NOISE_RX 同一张表，先长后短（单字动词放最后），
    # 否则「查一下」先被"查"吃掉、残留"一下"误触发（实测踩过）
    r"(按照|根据|通过|针对|比较|较|偏|太|挺|很|非常|特别|稍微|略|有点"
    r"|平均|占比|比例|同比|环比|增长|下降|最高|最低|最大|最小|最多|最少|中位数"
    r"|总共|一共|所有|全部|截至|累计|卖了多少|卖了|卖出|销量|销售额|销售金额|营业额"
    r"|交易额|金额|花费|花了|消费|收入|成本|利润|多少件|多少个|多少条|多少笔|多少单"
    r"|多少位|多少次|多少|什么|几个|几件|几条|数量|总数|总量|订单数|客户数|件数|笔数"
    r"|订单|商品|客户|用户|会员|产品|货品"
    r"|品牌|品类|类目|分类|渠道|城市|地区|省份|月份|状态|等级|性别|评分|评价|退款|售后|库存|单价|价格"
    r"|每个|各|按|分|分别|不同|哪些|排名|排行|top|前[0-9]+|最近|近|现在|目前|当前"
    r"|上?个?月|本?月|上?个?年|今年|去年|年度|本月|上月|日|天|周|季度"
    r"|低于|高于|大于|小于|不超过|超过|至少|至多|不少于|不多于|以下|以上|之间"
    r"|月份|上旬|中旬|下旬|年初|年中|年底|年|下的|号"
    r"|是多少|是什么|情况|数据|统计|查询|看看|看一下|查一下|请问|麻烦|帮我|帮忙|告诉"
    r"|从|把|跟|和|与|对"
    r"|的|了|呢|吗|吧|啊|呀|件|个|条|笔|单|位|元|块钱|款"
    r"|看|查|问|说|聊|谈|做)", re.I)


def leftover_entity_text(question):
    """剥掉指标/维度/量词噪音后，问题里剩下的「实体词」。"""
    return _Q_NOISE_RX.sub("", normalize(question))


def suspicious_total(sql, question, db=None):
    """可疑全表总数判定：SQL 除样板删除条件外没有任何过滤，但问题剥掉
    噪音后还剩实体词——高度疑似模型把「找不到的实体」静默丢弃、
    返回了全局总数。

    只对 LLM 路径的聚合/明细结果做提示性检查；指标快路径不经过这里。
    db：库名。问题常带「excel_import库中」这类前缀，不剥掉的话残留的
    库名会被误当成实体词，触发 coverage 质询甚至丢弃正确结果（实测踩过）。
    """
    if literal_pairs(sql):
        return False                     # SQL 有实体取值条件，不存在"丢条件"
    if re.search(r"\bGROUP\s+BY\b", sql or "", re.I):
        # 分组结果不是"全表总数冒充实体"；即使实体被漏掉，也不该整批清空。
        return False
    q = question or ""
    if db:
        for pat in ("%s库中" % db, "%s库里" % db, "%s库" % db, db):
            q = q.replace(pat, "")
    left = leftover_entity_text(q)
    # 剩余为纯数字/过短 → 无实体；否则可疑
    left = re.sub(r"[\d.\-]+", "", left)
    return len(left) >= 2


def llm_rewrite(question, sql, prompt, timeout_s, mode="empty"):
    """第 2 跳：LLM 重写（≤1 次）。prompt 复用生成阶段的同一份。

    mode="empty"    SQL 合法但 0 行（实体写进了条件但没匹配上）
    mode="coverage" SQL 里根本没有实体过滤条件（疑似全表总数冒充实体的数据）
    """
    t0 = time.time()
    if mode == "coverage":
        user = COVERAGE_USER_TMPL
    else:
        user = EMPTY_USER_TMPL % (question or "")[:80]
    msgs = [{"role": "system", "content": EMPTY_SYSTEM},
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": sql},
            {"role": "user", "content": user}]
    reply = dbmod.call_llm(msgs, timeout=int(max(5, timeout_s)))
    return _clean_sql_reply(reply), int((time.time() - t0) * 1000)


# ---------------------------------------------------------------- 主入口
def attempt(question, sql, prompt, catalog_dir, db, tables,
            t0, timeout_s, probe_fn=None, llm_fn=None, mode="empty"):
    """空结果修复主入口。返回 {action, sql, note}。

    mode="empty"：SQL 合法但 0 行，走「值画像 → LLM」两跳。
    mode="coverage"：SQL 无实体过滤条件（suspicious_total 判定可疑），
                     直接 LLM 质询，不做确定性探测（没有字面量可匹配）。

    action:
      rewritten_deterministic  第 1 跳改写成功（0 LLM）
      rewritten_llm            第 2 跳重写（1 次 LLM），sql 待 plugin 重新 guard
      genuine_empty            字面量与库中取值完全一致——空是真没有数据
      confirmed_global         coverage 模式：LLM 确认问题确属全局统计，原 SQL 无误
      no_such_entity           coverage 模式：取值列里确实没有该实体
                               （调用方应丢弃全表总数，如实返回空）
      skipped                  没有可探测的字符串条件（纯时间/数字/聚合查询）
      no_llm / no_budget       具备探测条件但没动 LLM（未配 key / 预算耗尽）
    """
    if mode == "coverage":
        return _attempt_coverage(question, sql, prompt, t0, timeout_s,
                                 llm_fn=llm_fn)
    note_parts = []
    pairs = [p for p in literal_pairs(sql)]
    if not pairs:
        return {"action": "skipped", "sql": None,
                "note": "SQL 没有字符串比较条件，空结果不走实体修复"}

    cache = {}
    probes = 0
    rewrites = []          # (full, new_full)
    exact_hits = 0
    need_llm = False

    for p in pairs[:6]:
        if probes >= MAX_PROBES or len(rewrites) >= MAX_REWRITE_LITERALS:
            break
        if is_pii_column(p["col"]):
            note_parts.append("%s 是 PII 列，不探测不重写" % p["col"])
            continue
        table = resolve_column(catalog_dir, db, p["col"], cache)
        if not table:
            continue
        vals = catalog_samples(catalog_dir, db, table, p["col"])
        if probe_fn is not None:
            live = probe_fn(table, p["col"])
        else:
            try:
                live = distinct_values(db, table, p["col"])
            except Exception:  # noqa: BLE001  探测失败就当没有现值
                live = []
        probes += 1
        vals = list(dict.fromkeys((vals or []) + (live or [])))
        kind, payload = best_match(p["term"], vals)
        if kind == "exact":
            exact_hits += 1
        elif kind == "fuzzy":
            rewrites.append((p["span"], p["full"],
                             "'%s'" % str(payload).replace("'", "''")))
            note_parts.append("%s='%s' → '%s'" % (p["col"], p["value"], payload))
        elif kind == "ambiguous":
            need_llm = True
            note_parts.append("%s='%s' 多候选歧义 %s" % (p["col"], p["value"], payload))
        else:
            need_llm = True
            note_parts.append("%s='%s' 无候选命中" % (p["col"], p["value"]))

    new_sql = sql
    if rewrites:
        # 按 span 从右往左替换，避免前面的替换让后面的位置失效
        for span, full, new_full in sorted(rewrites, key=lambda x: -x[0][0]):
            s, e = span
            new_sql = new_sql[:s] + new_full + new_sql[e:]
        return {"action": "rewritten_deterministic", "sql": new_sql,
                "note": "值画像确定性改写：" + "；".join(note_parts[:4])}

    if exact_hits and not need_llm:
        # 注意：这里**不能**断言"数据本身就没有"。
        # 实测「家用电器有哪些」：字面量与取值完全一致（精确命中），
        # 但 0 行的真实原因是 SQL 少了 parent_id 那一层——分类是 level=1 父分类，
        # 商品挂在子分类下。原措辞"空结果是数据本身没有"把结构问题说成了没数据，
        # 上层据此告诉用户「共 0 行」。现在只陈述事实，成因交给 verify 定。
        return {"action": "genuine_empty", "sql": None,
                "note": "字面量与库中取值完全一致（%d 条精确命中），但结果为空；"
                        "原因不一定是没有数据，由 verify 复核" % exact_hits}
    if not need_llm:
        return {"action": "skipped", "sql": None,
                "note": "无可修复的字面量（日期/数字/PII 列）：" + "；".join(note_parts[:3])}

    # ---- 第 2 跳：LLM 兜底
    if _deadline(t0, timeout_s):
        return {"action": "no_budget", "sql": None,
                "note": "预算耗尽，未做 LLM 重写：" + "；".join(note_parts[:3])}
    if llm_fn is None and not dbmod.llm_available():
        return {"action": "no_llm", "sql": None,
                "note": "未配置 LLM_API_KEY，仅完成确定性探测：" + "；".join(note_parts[:3])}

    if llm_fn is not None:
        sql2, _ms = llm_fn(question, sql, prompt)
    else:
        remain = max(5, int(timeout_s - (time.time() - t0)))
        sql2, _ms = llm_rewrite(question, sql, prompt,
                                min(60, remain))
    if not sql2 or sql2.upper().startswith("NO_SQL") or sql2 == "NONE":
        return {"action": "genuine_empty", "sql": None,
                "note": "LLM 判断取值列里确实没有相关值：" + "；".join(note_parts[:3])}
    return {"action": "rewritten_llm", "sql": sql2,
            "note": "LLM 空结果重写：" + "；".join(note_parts[:3])}


def _deadline(t0, timeout_s):
    return (time.time() - t0) > max(1, int(timeout_s))


def _attempt_coverage(question, sql, prompt, t0, timeout_s, llm_fn=None):
    """coverage 模式：SQL 无实体条件，LLM 三选一（补条件 / NO_SQL / 确认全局）。"""
    if _deadline(t0, timeout_s):
        return {"action": "no_budget", "sql": None,
                "note": "预算耗尽，未做覆盖率质询"}
    if llm_fn is None and not dbmod.llm_available():
        return {"action": "no_llm", "sql": None,
                "note": "未配置 LLM_API_KEY，无法质询疑似全表总数"}
    if llm_fn is not None:
        sql2, _ms = llm_fn(question, sql, prompt)
    else:
        remain = max(5, int(timeout_s - (time.time() - t0)))
        sql2, _ms = llm_rewrite(question, sql, prompt,
                                min(60, remain), mode="coverage")
    if not sql2:
        return {"action": "no_such_entity", "sql": None,
                "note": "LLM 未给出修正，按实体不存在处理（丢弃全表总数）"}
    if sql2.upper().startswith("NO_SQL") or sql2 == "NONE":
        return {"action": "no_such_entity", "sql": None,
                "note": "取值列里确实没有该实体（丢弃全表总数，如实返回空）"}
    if normalize(sql2) == normalize(sql):
        return {"action": "confirmed_global", "sql": None,
                "note": "LLM 确认问题确属全局统计，原 SQL 保留"}
    return {"action": "rewritten_llm", "sql": sql2,
            "note": "覆盖率质询：LLM 补上了实体过滤条件"}
