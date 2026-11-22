# -*- coding: utf-8 -*-
"""会话上下文与分析。

## 解决什么

现状：每条消息完全独立，用户问完「每个城市多少订单」再问「那广州呢」，
系统不知道「那」指什么。

另外：查数结果直接渲染表格，客服/运营看不懂，需要有人解读。

## 两个能力分开做

  1. 会话记忆  —— 拼最近几轮的真实数据（不是摘要）给 LLM
  2. 数据分析  —— 用户要解读时才调，且带上完整数据

## 关键设计：记忆里存什么

**存结构化数据，不存自然语言摘要。**

为什么：用户追问「那广州呢」，模型需要知道上一轮查的是"每个城市的订单数"，
以及结果长什么样。如果只存一句"我帮你查了订单数据"，模型没法接话。
"""
import json

# 最近几轮进上下文
HISTORY_TURNS = 4
# 每轮结果最多带几行（避免上下文爆炸）
HISTORY_ROWS = 8
# 上下文总字符上限
HISTORY_CHARS = 3000

# 追问信号：出现这些词说明用户在接着上一轮说
FOLLOWUP_MARKERS = ("那", "这个", "那个", "它", "再", "还有", "上面", "刚才",
                    "其中", "这些", "那些", "呢")


def is_followup(text):
    """判断是否是追问（需要上下文才能理解）。

    实测教训：「那深圳呢」这种句式，虽然带实体（深圳），
    但它问的是「深圳的什么」——必须靠上文才知道。
    所以不能只判断「有没有实体」，要看「有没有省略」。
    """
    t = (text or "").strip()
    if not t:
        return False
    # 起始追问词 + 短句 = 典型省略式追问（那深圳呢 / 这个呢 / 还有呢）
    if any(t.startswith(m) for m in FOLLOWUP_MARKERS) and len(t) <= 15:
        return True
    # 「X呢」句式：本质上是在问「X 的情况如何」，没有上文无法回答
    if t.endswith("呢") and len(t) <= 15:
        return True
    # 含指代词（它/这个/那个/上面）
    has_pronoun = any(m in t for m in ("它", "这个", "那个", "上面", "刚才", "其中"))
    has_entity = any(m in t for m in ("订单", "客户", "商品", "退款", "评价",
                                      "销售额", "城市", "分类", "快递", "支付"))
    return has_pronoun and not has_entity


def _rows_brief(rows, limit=HISTORY_ROWS):
    """结果行瘦身：保留前几行 + 总数。"""
    if not isinstance(rows, list):
        return rows
    if len(rows) <= limit:
        return rows
    return {"_preview": rows[:limit], "_total_rows": len(rows)}


def build_history(messages, turns=HISTORY_TURNS):
    """从消息记录里拼出对话上下文。

    返回 [{"role": "user"/"assistant", "content": str}, ...]

    每条 assistant 消息尽量带上当轮的**真实数据**，而不是只带文字回答。
    """
    if not messages:
        return []
    # 只取最近 N 轮（一轮 = user + assistant）
    recent = messages[-(turns * 2):]
    out = []
    for m in recent:
        role = m.get("role")
        content = m.get("content") or ""
        meta = m.get("meta") or {}
        if role == "user":
            out.append({"role": "user", "content": content[:300]})
            continue
        if role != "assistant":
            continue
        # assistant：把结构化结果附在文字后面
        parts = [content[:400]]
        env = meta.get("envelope") or {}
        data = env.get("data") or {}
        rows = data.get("rows")
        if isinstance(rows, list) and rows:
            brief = _rows_brief(rows)
            parts.append("[当轮数据] %s" % json.dumps(
                brief, ensure_ascii=False, default=str)[:800])
        cols = data.get("columns")
        if cols:
            parts.append("[列] %s" % ", ".join(str(c) for c in cols))
        out.append({"role": "assistant", "content": "\n".join(parts)})

    # 字符预算：从最早开始丢
    total = sum(len(x["content"]) for x in out)
    while total > HISTORY_CHARS and len(out) > 2:
        total -= len(out[0]["content"])
        out.pop(0)
    return out


# 轻量背景（非追问也带一点上文）：只回顾最近 2 个问题 + 一次结果形状
HINT_TURNS = 2
HINT_CHARS = 220   # 背景串总长上限；远小于完整 history 的 3000


def build_context_hint(messages, turns=HINT_TURNS, max_chars=HINT_CHARS):
    """给「独立新问题」拼一段轻量会话背景（声明式，不是对话消息）。

    ## 为什么需要（2026-11-21）

    is_followup 是「宁丢不错」的：三条规则没命中的省略式问句
    （如上一问是「每个城市有多少订单」，本轮「按销售额排序」「广州的明细」）
    会被判成独立问题，上文全丢，模型只看到一句残缺指令。
    全量 history 又不能直接给——一给就禁用规则路由，且实测
    LLM 会拿历史里的旧数据直接作答（server.py 实测注释）。

    折中方案：拼一段**事实型背景说明**（聊过什么、结果长什么样），
    由 server 传给 orchestrator，经 system 通道注入决策/总结 prompt。
    它不进路由判定参数、不进缓存、不进快路径，也不拼进用户问题文本
    （nl2s 对 question 做 BM25/FAQ 词法匹配，拼进去会污染）。

    内容只含「上一问了什么 + 结果形状（行数/列名）」，不带数据行——
    模型需要的是"知道聊过什么"，不是旧数据本身。
    """
    if not messages:
        return ""
    # 最近 N 个用户问题（不含本轮——server 传入前已剔除）
    qs = []
    for m in reversed(messages):
        if m.get("role") != "user":
            continue
        c = (m.get("content") or "").strip()
        if c and c not in qs:
            qs.append(c[:60])
        if len(qs) >= turns:
            break
    # 最近一次结果形状：行数 + 列名（从落库 meta 的 envelope 里取）
    shape = ""
    for m in reversed(messages):
        if m.get("role") != "assistant":
            continue
        data = ((m.get("meta") or {}).get("envelope") or {}).get("data") or {}
        rows = data.get("rows")
        cols = data.get("columns")
        if isinstance(rows, list) and rows:
            shape = "，最近一次返回 %d 行%s" % (
                len(rows), ("（列：%s）" % ", ".join(str(c) for c in cols[:4]))
                if cols else "")
            break
    if not qs:
        return ""
    bg = "此前聊过：" + "；".join("「%s」" % q for q in qs) + shape
    return bg[:max_chars]


def rewrite_followup(text, messages):
    """把追问改写成完整问题（用规则，不调 LLM）。

    例：上一轮「每个城市有多少订单」+ 本轮「那广州呢」
        -> 「广州的每个城市有多少订单」这种语法不通，所以改成附加说明。
    """
    if not is_followup(text):
        return text
    # 找上一轮 user 消息作为主题。
    # 注意：消息列表里通常已经包含当前这条，要跳过它（实测踩过：
    # 不跳过的话找到的是自己，改写成 "那广州呢（承接上文：那广州呢）"。
    prev = None
    cur = (text or "").strip()
    seen_current = False
    for m in reversed(messages or []):
        if m.get("role") != "user":
            continue
        c = (m.get("content") or "").strip()
        if not seen_current and c == cur:
            seen_current = True
            continue
        prev = c
        break
    if not prev or prev == cur:
        return text
    return "%s（承接上文：%s）" % (text, prev[:60])