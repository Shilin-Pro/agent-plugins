# -*- coding: utf-8 -*-
"""结果校验（reflect / verify 的确定性部分）。

## 解决什么

`empty_repair` 已经会试着**修**空结果（改字面量、LLM 重写一次），但它修不动时
会断言 `genuine_empty`（"字面量与库中取值完全一致——空是真没有数据"）。
实测这个断言会误判：

    「家用电器有哪些」
      → 模型 SQL 少了 parent_id 那一层（它是 level=1 父分类）
      → 0 行
      → empty_repair 判 genuine_empty
      → 上层当成"确认没数据" → 告诉用户「共 0 行」
    而实际上「家用电器」下有 2 个子分类、共 4 个商品。

**错的断言比不判更糟**：它关闭了后续所有修复的可能。

本模块只做**定性**，不做修复、不调 LLM：
拿到 (问题, SQL, 结果) 后回答"这个结果可信吗；不可信属于哪一类"，
并把结论翻译成一句人话，供总结阶段直接引用。

## 为什么用规则不用 LLM

- 这里要判的都是**结构性事实**（值不存在 / 被截断 / 维度没分组），规则比模型准；
- 让模型判"结果对不对"得把数据再读一遍，成本 +1 跳且不可复现；
- 项目已有一条教训：拿不准的判定不能给断言（`genuine_empty` 就是这么错的）。
  所以本模块的每条 issue 都只陈述**能验证的事实**，不猜业务意图。

## 分工

    empty_repair  尝试修复（确定性值画像 → 1 次 LLM 重写）
    verify        修复完之后，给最终结果定性

## 严重度

    block  结果不可信，必须告诉用户（否则用户以为查到了）
    warn   可疑，附注说明即可
"""

import re

try:
    from . import db as dbmod
    from . import empty_repair
except ImportError:                       # 允许直接跑
    import db as dbmod                    # type: ignore
    import empty_repair                   # type: ignore

BLOCK = "block"
WARN = "warn"

# 从 SELECT/UPDATE 里抓「表 别名」，用于把列名定位到表（DISTINCT 探查要用）
_TABLE_ALIAS = re.compile(
    r"(?:FROM|JOIN)\s+`?(?:[A-Za-z0-9_]+`?\.`?)?([A-Za-z0-9_]+)`?"
    r"(?:\s+(?:AS\s+)?`?([A-Za-z0-9_]+)`?)?", re.I)

_SCALAR_Q = re.compile(r"(多少|几个|几单|几件|总数|合计|一共|总共|总共有|是多少)")
_LIST_Q = re.compile(r"(有哪些|哪些|明细|清单|分别|列出|列一下|都有什么)")
_AGG_RX = re.compile(r"\b(COUNT|SUM|AVG|MAX|MIN)\s*\(", re.I)


def _issue(code, severity, message, hint=""):
    return {"code": code, "severity": severity,
            "message": message, "hint": hint}


def _alias_map(sql):
    """{别名或表名: 表名}，用于把 literal_pairs 里的列定位到表。"""
    out = {}
    for m in _TABLE_ALIAS.finditer(sql or ""):
        table, alias = m.group(1), m.group(2)
        if not table:
            continue
        out[table.lower()] = table
        if alias and alias.lower() not in ("where", "on", "join", "group",
                                           "order", "limit", "left", "inner",
                                           "as", "and", "or", "set"):
            out[alias.lower()] = table
    return out


def _distinct(db, table, col, cap=50):
    """取某列的真实取值。失败返回 None（调用方跳过，不报错）。"""
    if not db or not table or not col:
        return None
    sql = "SELECT DISTINCT `%s` FROM `%s`.`%s` LIMIT %d" % (col, db, table, cap)
    try:
        rows, _cols, err = dbmod.execute(sql, db, max_rows=cap)
    except Exception:                      # noqa: BLE001
        return None
    if err:
        return None
    out = []
    for r in rows:
        v = r.get(col) if isinstance(r, dict) else (
            list(r.values())[0] if r else None)
        if v is not None:
            out.append(str(v))
    return out


# ---------------------------------------------------------------- V1 空结果归因

def _check_empty(question, sql, rows, db, issues):
    """0 行的三种原因必须分开——混在一起就是 genuine_empty 那个坑。

    empty_no_filter      SQL 压根没有取值过滤 → 表选错/条件过窄
    value_missing        过滤值在库里不存在 → 可以修（empty_repair 管）
    structurally_empty   过滤值存在，但结果为空 → **不是没数据**，是结构问题
    """
    if rows:
        return
    pairs = empty_repair.literal_pairs(sql)
    if not pairs:
        issues.append(_issue(
            "EMPTY_NO_FILTER", BLOCK,
            "查询没有任何取值过滤条件，却返回 0 行",
            "更可能是表选错或时间范围过窄，不是真的没有数据"))
        return
    amap = _alias_map(sql)
    missing, existing = [], []
    for p in pairs[:3]:
        alias = (p.get("alias") or "").lower()
        table = amap.get(alias) or amap.get((p.get("col") or "").lower())
        vals = _distinct(db, table, p.get("col"))
        if vals is None:
            continue
        term = empty_repair.normalize(p.get("term") or "")
        if not term:
            continue
        if any(term in empty_repair.normalize(v) for v in vals):
            existing.append((p, vals))
        else:
            missing.append((p, vals))
    if missing:
        p, vals = missing[0]
        issues.append(_issue(
            "VALUE_MISSING", BLOCK,
            "过滤值「%s」在 %s 里不存在，所以查不到数据" % (p["term"], p["col"]),
            "该列现有取值：%s" % "、".join(vals[:6])))
        return
    if existing:
        p, vals = existing[0]
        issues.append(_issue(
            "STRUCTURALLY_EMPTY", BLOCK,
            "过滤值「%s」在 %s 里确实存在（该列共 %d 个取值），但查询结果为空——"
            "这不等于「没有数据」" % (p["term"], p["col"], len(vals)),
            # 只给"可能的方向"，不假装能诊断到具体原因：
            # 实测同一个 code 背后至少有三种成因（条件自相矛盾 / 父子层级没展开 /
            # 业务上压根没记录这种状态），指死一种会误导用户。
            "常见原因：条件之间互相矛盾、父子层级没展开、多表关联少了条件；"
            "也可能是这个库根本不记录这类状态。建议换一种问法，"
            "或先确认要查的东西在库里有没有对应字段"))


# ---------------------------------------------------------------- V2 截断

def _check_truncated(rows, max_rows, issues):
    if not rows or not max_rows:
        return
    if len(rows) >= int(max_rows):
        issues.append(_issue(
            "TRUNCATED", WARN,
            "结果正好 %d 行，已达到上限，实际可能更多" % len(rows),
            "缩小范围或明确「前 N 条」"))


# ---------------------------------------------------------------- V3 维度没分组

def _check_dimension(question, sql, rows, sem, issues):
    """问题按某个维度问，但 SQL 没分组 → 结果多半是全局汇总。"""
    if not rows or not sem:
        return
    if re.search(r"\bGROUP\s+BY\b", sql or "", re.I):
        return
    q = question or ""
    hit = []
    for key, d in (sem.get("_dims") or {}).items():
        for syn in (d.get("synonyms") or []):
            if syn and syn in q:
                hit.append(d.get("label") or key)
                break
    if hit:
        issues.append(_issue(
            "DIM_MISSING", WARN,
            "问题按「%s」问，但结果没有按它分组" % "、".join(hit[:3]),
            "拿到的可能是全局汇总值"))


# ---------------------------------------------------------------- V4 形状不匹配

def _check_shape(question, sql, rows, issues):
    q = question or ""
    scalar = bool(_SCALAR_Q.search(q))
    listing = bool(_LIST_Q.search(q))
    if scalar and listing:
        return                            # 「有哪些，分别多少」两种都占，不判
    # 「每个城市有多少订单」也含"多少"，但它按维度分组，多行才是对的。
    # 两个豁免：SQL 已 GROUP BY，或问题里有「每/各」这类分组词。
    grouped = bool(re.search(r"\bGROUP\s+BY\b", sql or "", re.I)
                   or re.search(r"(每个|各|分城市|分品牌|分渠道)", q))
    if scalar and len(rows) > 1 and not grouped:
        issues.append(_issue(
            "SHAPE_SCALAR", WARN,
            "问的是总数，但返回了 %d 行" % len(rows),
            "结果可能没有聚合到单个值"))
    if listing and len(rows) == 1 and _AGG_RX.search(sql or ""):
        issues.append(_issue(
            "SHAPE_LIST", WARN,
            "问的是清单，但只返回 1 行聚合值",
            "可能把明细问题当成了统计问题"))


# ---------------------------------------------------------------- 入口

def check(question, sql, rows, columns=None, db=None, sem=None,
          max_rows=100):
    """给最终结果定性。

    返回 {"issues": [...], "summary": "一句人话（无可信问题时为空）",
          "blocked": bool}
    summary 是给**总结模型和用户**看的，不是 debug 信息——
    所以只陈述事实 + 下一步该怎么办，不写 code。
    """
    issues = []
    try:
        _check_empty(question, sql or "", rows or [], db, issues)
        _check_truncated(rows or [], max_rows, issues)
        _check_dimension(question, sql or "", rows or [], sem, issues)
        _check_shape(question, sql or "", rows or [], issues)
    except Exception as e:                # noqa: BLE001  校验绝不影响主链路
        issues = [_issue("VERIFY_ERROR", WARN,
                         "结果校验没跑完：%s" % str(e)[:80], "")]
    blocks = [i for i in issues if i["severity"] == BLOCK]
    warns = [i for i in issues if i["severity"] == WARN]
    if blocks:
        summary = blocks[0]["message"]
        if blocks[0].get("hint"):
            summary += "。" + blocks[0]["hint"]
    elif warns:
        summary = "；".join(i["message"] for i in warns[:2])
    else:
        summary = ""
    return {"issues": issues, "summary": summary, "blocked": bool(blocks)}
