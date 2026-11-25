# -*- coding: utf-8 -*-
"""结果直接渲染：跳过 hop2 的 LLM 总结。

## 为什么这么做

实测单次查数 14.1s，其中 hop2 总结占 5.2s（37%）。但查数的结果是结构化表格，
让 LLM 复述一遍有三个问题：

  1. 慢：5.2 秒
  2. 可能改数字（幻觉）
  3. 可能漏行（100 行只提 5 行）

直接渲染表格：0 秒、零误差、不漏行。

## 什么时候仍然要 LLM

  - 结果行很少（<= 5）且是聚合值 -> 需要解释，值得调 LLM
  - 数据异常（0 行 / 报错）-> 需要给建议
  - 用户明确问"为什么/分析一下"
"""
import json

# 多少行以上直接渲染。
# 实测调成 2：排行榜类（前5个商品）LLM 复述要 5.4s，而表格本来就更清楚。
# 只有 1 行多列（如某商品的多个属性）才值得让 LLM 组织语言。
DIRECT_RENDER_MIN_ROWS = 2

# 这些提问需要解释，不是单纯要数据。
# 补全常见问法：客服/运营不会说"请分析"，他们会说"这说明什么""看不懂"。
ANALYSIS_MARKERS = (
    "为什么", "原因", "分析", "建议", "怎么看", "有没有问题", "正常吗",
    "异常", "趋势", "对比一下", "评价", "说明什么", "说明啥", "是什么意思",
    "什么意思", "看不懂", "看不懂这个", "解读", "解读一下", "看出来",
    "结论", "总结一下", "帮我理解", "怎么理解", "代表什么", "意味着",
)


def _fmt_cell(v):
    """单元格格式化：None/空串/长文本都处理。"""
    if v is None:
        return "—"
    if isinstance(v, float):
        # 金额保留两位，其他去掉多余小数
        if abs(v - round(v)) < 1e-9:
            return str(int(round(v)))
        return ("%.2f" % v).rstrip("0").rstrip(".")
    if isinstance(v, bool):
        return "是" if v else "否"
    s = str(v)
    if len(s) > 60:
        s = s[:57] + "…"
    return s.replace("|", "\\|")


# 表格最多渲染多少行。
# 2026-11-24 从 50 提到 100：查询侧本身就有 100 行上限（nl2s DEFAULT_MAX_ROWS），
# 渲染层再砍到 50 会出现"表格 50 行、下面却写仅展示前 100 行"的自相矛盾，
# 用户没法判断到底看没看全。两边对齐到同一个数，声明才可信。
MAX_TABLE_ROWS = 100


def render_table(rows, columns=None, max_rows=MAX_TABLE_ROWS):
    """把结果行渲染成 Markdown 表格。

    截断声明只在这里出一次；调用方不要再补"仅展示前 N 行"，
    否则两个来源的数字会打架（实测出现过 50 vs 100）。
    """
    if not rows:
        return ""
    cols = list(columns or rows[0].keys())
    if not cols:
        return ""
    out = []
    out.append("| " + " | ".join(str(c) for c in cols) + " |")
    out.append("|" + "|".join("---" for _ in cols) + "|")
    shown = rows[:max_rows]
    for r in shown:
        out.append("| " + " | ".join(_fmt_cell(r.get(c)) for c in cols) + " |")
    if len(rows) > max_rows:
        out.append("")
        out.append("_（本次结果 %d 行，表格展示前 %d 行）_" % (len(rows), max_rows))
    return "\n".join(out)


def should_answer_directly(query, plugin, envelope):
    """判断能否跳过 LLM 总结。返回 (bool, 原因)。"""
    if plugin != "nl2s":
        return False, "非查数插件"
    if not (envelope or {}).get("ok"):
        return False, "执行失败，需要 LLM 给建议"
    data = envelope.get("data") or {}
    rows = data.get("rows")
    if not isinstance(rows, list):
        return False, "没有结果行"
    if not rows:
        return False, "0 行结果，需要解释"
    q = query or ""
    for m in ANALYSIS_MARKERS:
        if m in q:
            return False, "用户要分析不要数据（含\"%s\"）" % m
    if len(rows) >= DIRECT_RENDER_MIN_ROWS:
        return True, "%d 行结果，表格比复述清楚" % len(rows)
    if len(rows) == 1 and len(rows[0]) == 1:
        # 单值结果（如 COUNT(*)），直接给比 LLM 复述可靠
        return True, "单值结果"
    return False, "%d 行多列，交给 LLM 解释更好" % len(rows)


def wants_analysis(query):
    """用户是要解读，不是只要数据。"""
    q = query or ""
    for m in ANALYSIS_MARKERS:
        if m in q:
            return True
    return False


def build_answer(query, plugin, envelope, with_sql=True):
    """直接渲染答案（不调 LLM）。返回 markdown 文本。"""
    data = envelope.get("data") or {}
    rows = data.get("rows") or []
    cols = data.get("columns") or (list(rows[0].keys()) if rows else [])
    parts = []

    # 单值结果单独说清楚
    if len(rows) == 1 and len(cols) == 1:
        v = rows[0].get(cols[0])
        parts.append("**%s**" % _fmt_cell(v))
    else:
        parts.append("共 **%d** 行。" % len(rows))
        parts.append("")
        parts.append(render_table(rows, cols))

    sql = data.get("sql") if with_sql else None
    if sql:
        parts.append("")
        parts.append("<details><summary>查看 SQL</summary>")
        parts.append("")
        parts.append("```sql")
        parts.append(sql)
        parts.append("```")
        parts.append("</details>")

    # 截断透明（审计 P0-4）：结果被 max_rows 截断时必须让用户看见，
    # 否则"共 2 行"会被当成"全量就 2 行"——比报错更误导。
    if data.get("truncated"):
        limit = data.get("row_limit")
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = MAX_TABLE_ROWS
        parts.append("")
        parts.append("_（本次查询最多只取 %d 行；如果库里符合条件的记录更多，"
                     "这里看不到全部。需要全量请点「下载 Excel」。）_" % limit)

    return "\n".join(parts)