# -*- coding: utf-8 -*-
"""会话上下文：滑动窗口 + 分析。

## 解决什么

每条消息原本完全独立，用户问完「每个城市多少订单」再问「那广州呢」，
系统不知道「那」指什么；多聊几轮之后，更早的话题会整段消失。

## 三个能力分开做

  1. 滑动窗口  —— 在预算内保留最近的对话，装不下的压缩成摘要，不直接丢
  2. 会话背景  —— 非追问轮的一句话事实（走 system 通道，不进路由/缓存）
  3. 数据分析  —— 用户要解读时才调，且带上完整数据

## 关键设计：记忆里存什么

**存结构化数据，不存自然语言摘要。**

为什么：用户追问「那广州呢」，模型需要知道上一轮查的是"每个城市的订单数"，
以及结果长什么样。如果只存一句"我帮你查了订单数据"，模型没法接话。

## 滑动窗口为什么这样设计（2026-11-24 重写）

原来的做法是「取最近 4 轮 → 拼成字符串 → 超过 3000 字符就从最早开始 pop」。
三个毛病，都是"聊几轮就断"的直接原因：

  1. **丢的是整条消息**，pop 到 assistant 开头时 role 交替被破坏；
  2. **最早的话题最先被丢**——而那通常是整场对话的主题锚点；
  3. **每轮都塞 800 字数据 JSON**，4 轮就吃满预算，实际能留的轮次比看起来少。

现在的三层结构：

    ┌ 锚点   会话第一句实质问题（定义主题），永久保留
    ├ 摘要   被挤出窗口的轮次压成「还问过：A、B、C」（规则生成，不调 LLM）
    └ 最近轮 从最近往前装到预算满为止；只有最近 2 轮带数据行，更早只留行数+列名

角色只用 user/assistant（`router.decision_messages` 只认这两个），
所以锚点+摘要合成一条带 `[会话背景，不是新问题]` 前缀的 user 消息。
"""
import json
import re

# ---------------------------------------------------------------- 预算

# 窗口总字符预算。decision(hop1) 与 summary(hop2) 各吃一遍，别贪。
HISTORY_CHARS = 3200
# 最多保留多少轮（预算之外的硬上限，防止超长会话无限增长）
TURN_MAX = 8
# 最近几轮带数据行；更早的只留「返回 N 行 + 列名」
DEEP_TURNS = 2
# 每轮结果最多带几行
HISTORY_ROWS = 8
# 单轮数据 JSON 上限
DATA_CHARS = 700
# 会话锚点 / 摘要 的字符上限
ANCHOR_CHARS = 120
DIGEST_CHARS = 360
DIGEST_ITEMS = 6
# 单条消息截断
MSG_USER_CHARS = 300
MSG_ASSIST_CHARS = 400

# 追问信号：出现这些词说明用户在接着上一轮说
FOLLOWUP_MARKERS = ("那", "这个", "那个", "它", "再", "还有", "上面", "刚才",
                    "其中", "这些", "那些", "呢")

# 业务实体词。两个及以上出现，就认为这句话自带主语/维度，不需要拿上文补。
_ENTITIES = ("订单", "客户", "商品", "退款", "评价", "销售额", "销量", "城市",
             "分类", "快递", "支付", "发货", "仓库", "品牌", "金额", "数量",
             "评分", "库存", "商品名", "明细")

# 省略式问句头部词（与 orchestrator.route._ELLIPSIS_HEAD 同口径）。
# 复制一份而不是 import：platform_app 不依赖 orchestrator，避免依赖倒挂。
_ELLIPSIS_HEAD = re.compile(
    r"^(那|这|它|其|再|还|另外|然后|接着|按|依|各|每|只|去|去掉|加上|换成|换|"
    r"排序|升序|降序|给我|帮我|看下|查下|查查|看看|呢|也|都|前\s*\d|top\s*\d|前几)")


def _looks_elliptical(text):
    """是否是省略式问句（脱离上文语义不完整）。

    **只认头部词，不靠长度**（2026-11-24 修正）。

    原来这条是 `len(t) <= 12 or 头部词`，把「本月销售额」「订单量」这种
    **完整但短**的问题也算成省略式，于是被拼上上一轮的问题：

        上一轮「员工出差住宿标准是多少」+ 本轮「本月销售额」
        → 改写成「员工出差住宿标准是多少，本月销售额」
        → 模型拿这句去决策，调了 kb，还把旧问题填进参数，
          弹出一张「确认执行 kb(question=员工出差住宿标准是多少)」的卡片

    串味的代价远大于"少补一点上下文"：宁可漏改（回答不够精确），
    也不要误改（把上一轮的问题当成本轮的）。
    """
    t = (text or "").strip()
    if not t:
        return False
    return bool(_ELLIPSIS_HEAD.match(t))


def _entity_hits(text):
    return sum(1 for w in _ENTITIES if w in (text or ""))


# 祈使词：「帮我看看售后」是**新指令**，不是上一轮的省略补充。
# 实测（2026-11-24）：把它当前缀拼成「每个城市有多少订单，帮我看看售后」，
# nl2s 会完全忽略"售后"，答成纯城市订单统计——换话题被上文吃掉了。
_IMPERATIVE = ("帮我", "帮忙", "给我", "看下", "看一下", "看看", "查下",
               "查一下", "查查", "麻烦", "我要", "我想", "来查", "来统计")


def _is_new_command(text):
    """是否是一条自带完整动作的新指令（不该被上文补全）。"""
    t = (text or "").strip()
    if not t:
        return False
    if t.startswith(_IMPERATIVE):
        return True
    # 「再帮我查一下退款」：祈使词不在开头，但自带实体 → 仍是完整指令
    if any(w in t for w in _IMPERATIVE) and _entity_hits(t) >= 1:
        return True
    return False

# 寒暄不进锚点/摘要（「你好」当主题会误导模型）
_PLEASANTRY = ("你好", "您好", "hi", "hello", "嗨", "在吗", "在不在",
               "谢谢", "多谢", "好的", "ok", "嗯", "收到", "明白")


def is_followup(text):
    """判断是否是追问（需要上下文才能理解）。

    实测教训：「那深圳呢」这种句式，虽然带实体（深圳），
    但它问的是「深圳的什么」——必须靠上文才知道。
    所以不能只判断「有没有实体」，要看「有没有省略」。

    注意：这个判定还控制缓存与规则路由（server.py 里 is_followup
    为真时不走缓存/指标快路径），所以保持"宁丢不错"的保守语义，
    不要为了让窗口多带点上下文而放宽。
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
    has_entity = _entity_hits(t) > 0
    return has_pronoun and not has_entity


def is_pleasantry(text):
    """是否是寒暄（「你好」「在吗」）。寒暄不进锚点/摘要，会误导模型。"""
    s = (text or "").strip().lower()
    if not s or len(s) > 8:
        return False
    return any(s == p or s.startswith(p) for p in _PLEASANTRY)


# 兼容旧名（内部调用点较多）
_is_pleasantry = is_pleasantry


def _rows_brief(rows, limit=HISTORY_ROWS):
    """结果行瘦身：保留前几行 + 总数。"""
    if not isinstance(rows, list):
        return rows
    if len(rows) <= limit:
        return rows
    return {"_preview": rows[:limit], "_total_rows": len(rows)}


def _turns(messages):
    """把消息流切成 [(user_msg, assistant_msg|None), ...]。

    一轮 = 一条 user + 其后第一条 assistant。同一条 user 后面若有多条
    assistant（重试/多步），只留最后一条——前面的是过程噪音。
    """
    turns = []
    cur_u, cur_a = None, None
    for m in messages or []:
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            if cur_u is not None:
                turns.append((cur_u, cur_a))
            cur_u, cur_a = m, None
        elif role == "assistant" and cur_u is not None:
            cur_a = m
    if cur_u is not None:
        turns.append((cur_u, cur_a))
    return turns


def _assistant_brief(m, deep):
    """assistant 消息瘦身。deep=True 带数据行，否则只留行数+列名。"""
    if not m:
        return ""
    content = (m.get("content") or "").strip()
    parts = [content[:MSG_ASSIST_CHARS]]
    data = ((m.get("meta") or {}).get("envelope") or {}).get("data") or {}
    rows = data.get("rows")
    cols = data.get("columns") or []
    if isinstance(rows, list) and rows:
        if deep:
            parts.append("[当轮数据] %s" % json.dumps(
                _rows_brief(rows), ensure_ascii=False, default=str)[:DATA_CHARS])
        else:
            # 浅层：只给形状。给值会诱导模型复述旧数字（server.py 实测注释）
            parts.append("[当轮返回 %d 行]" % len(rows))
    if cols:
        parts.append("[列] %s" % ", ".join(str(c) for c in cols[:8]))
    return "\n".join(p for p in parts if p)


def _anchor_of(turns):
    """会话锚点：第一条实质性 user 问题（跳过硬暄）。"""
    for u, _a in turns:
        c = (u.get("content") or "").strip()
        if c and not _is_pleasantry(c):
            return c[:ANCHOR_CHARS]
    return ""


def build_history(messages, turns=None, budget=None, anchor=None):
    """滑动窗口：在预算内保留最近的对话，装不下的压成摘要。

    返回 [{"role": "user"/"assistant", "content": str}, ...]，
    保证以 user 开头（锚点/摘要块或第一条保留的问题）。

    turns:  最多保留多少轮（默认 TURN_MAX）。传了就同时受它和预算约束。
    budget: 字符预算（默认 HISTORY_CHARS）。
    anchor: 会话第一句实质问题。由调用方单独查（store.first_message）——
            窗口只读最近 N 条，长会话里第一句根本不在其中，不单独给就丢了。
    """
    tlist = _turns(messages)
    if not tlist and not anchor:
        return []
    max_turns = turns if turns else TURN_MAX
    budget = budget if budget else HISTORY_CHARS

    if not anchor:
        anchor = _anchor_of(tlist)

    # 从最近往前装，装到预算满为止
    keep_rev = []
    used = 0
    for idx in range(len(tlist) - 1, -1, -1):
        u, a = tlist[idx]
        uc = (u.get("content") or "").strip()[:MSG_USER_CHARS]
        if not uc:
            continue
        deep = len(keep_rev) < DEEP_TURNS
        ac = _assistant_brief(a, deep)
        cost = len(uc) + len(ac) + 8          # 8 = 角色/换行的大致开销
        # 至少装一轮：哪怕单轮就超预算，也不能给空窗口
        if keep_rev and used + cost > budget:
            break
        keep_rev.append((uc, ac))
        used += cost
        if len(keep_rev) >= max_turns:
            break
    keep = list(reversed(keep_rev))

    # 被挤出去的轮次压成摘要（只留问题，不带答）
    dropped = tlist[:len(tlist) - len(keep)]
    digest = []
    for u, _a in dropped:
        c = (u.get("content") or "").strip()
        if not c or _is_pleasantry(c):
            continue
        if anchor and c[:ANCHOR_CHARS] == anchor:
            continue                          # 锚点单独展示，别重复一遍
        if c not in digest:
            digest.append(c[:24])
    if len(digest) > DIGEST_ITEMS:
        digest = digest[-DIGEST_ITEMS:]       # 留离现在最近的几条

    # 锚点已在保留窗口里就不重复（用整条相等比，别用子串——
    # 「订单量」是「本月订单量趋势」的子串，子串判会漏掉锚点）
    bg = []
    if anchor and not any(uc.strip() == anchor for uc, _ in keep):
        bg.append("开场问的是：「%s」" % anchor)
    if digest:
        line = "更早还问过：" + "；".join("「%s」" % d for d in digest)
        bg.append(line[:DIGEST_CHARS])

    out = []
    if bg:
        out.append({"role": "user",
                    "content": "[会话背景，不是新问题，不要直接回答这段]\n"
                               + "\n".join(bg)})
    for uc, ac in keep:
        out.append({"role": "user", "content": uc})
        if ac:
            out.append({"role": "assistant", "content": ac})
    return out


# ---------------------------------------------------------------- 轻量背景
# 轻量背景（非追问也带一点上文）：只回顾最近 2 个问题 + 一次结果形状
HINT_TURNS = 2
HINT_CHARS = 400   # 背景串总长上限；远小于完整窗口的 3200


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

    ## 2026-11-24 回滚：**不给答案，只给问题和形状**

    曾经给每轮配一句回答摘要（≤60 字），想让模型理解"上一轮结论是什么"。
    线上实测串味（用户截图）：
        问「哪个城市会员多」
        → 生成的 SQL 变成 SELECT (SUM 总销售额) AS total_sales,
                                      (会员最多的城市) AS top_city
        模型把背景里**上一轮的「总额售额」也一起答了**。
    原因就是这个摘要把旧数字递到了模型面前。server.py 早就写过这条注释
    （"给值会诱导模型复述旧数字"），我还是踩了。现在回到只给形状：
    知道"聊过什么、返回多大"够用来理解指代，不够用来抄数字。
    """
    if not messages:
        return ""
    tlist = _turns(messages)

    # 最近 N 个问题（时间正序）。只列问题，不带回答内容。
    picked = tlist[-turns:] if turns else tlist
    qs = []
    for u, _a in picked:
        q = (u.get("content") or "").strip()
        if not q or _is_pleasantry(q):
            continue
        q = q[:60]
        if q in qs:
            continue
        qs.append(q)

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
    body = "；".join("「%s」" % q for q in qs)
    bg = "此前聊过：" + body + shape
    return bg[:max_chars]


def build_window(messages, is_followup=False, turns=None, budget=None,
                 anchor=None):
    """统一入口：一次算好窗口和背景，避免 server 分别调用两套逻辑。

    追问 → 完整滑动窗口（history），不带 hint（否则同一份上下文说两遍）；
    非追问 → 空 history + 轻量背景，保住规则路由与缓存。

    anchor: 会话第一句（store.first_message 单独查）。长会话里它不在
            最近 N 条中，不传就会丢锚点。

    返回 {"history": [...], "hint": str, "stats": {...}}。
    stats 只用于日志/trace，不进 prompt。
    """
    hist = (build_history(messages, turns=turns, budget=budget, anchor=anchor)
            if is_followup else [])
    hint = "" if is_followup else build_context_hint(messages)
    return {
        "history": hist,
        "hint": hint,
        "stats": {
            "turns_in": len(_turns(messages)),
            "history_msgs": len(hist),
            "history_chars": sum(len(x["content"]) for x in hist),
            "hint_chars": len(hint),
            "has_anchor": bool(anchor),
            "mode": "window" if is_followup else "hint",
        },
    }


def rewrite_followup(text, messages):
    """把追问/省略式问句改写成能独立理解的问题（用规则，不调 LLM）。

    ## 为什么省略式也要改写（2026-11-24 实测）

    「按销售额排序」单独喂给 nl2s 会 `GROUP BY product_name`（按商品）；
    加上上文「每个城市有多少订单」之后，生成的是 `GROUP BY receiver_city`。
    同一个问题，差的就是那半句上下文——这才是"聊几轮就断"的主因，
    不是窗口装不下。

    原来只在 `is_followup` 为真时改写，而「按销售额排序」三条追问规则
    都不命中（不带指代词、不以呢结尾、不以"那"开头），被当成独立问题，
    上文全丢。现在有历史时，省略式问句也一并改写。

    两种改写格式（都实测能被 nl2s 正确理解）：
      - 追问（那广州呢）  → 「那广州呢（承接上文：每个城市有多少订单）」
                            不能加前缀，会变成「每个城市有多少订单，那广州呢」
      - 省略式（按销售额排序）→ 「每个城市有多少订单，按销售额排序」
                            补成一句完整人话，词法匹配最干净

    改写只影响发给 LLM 的文本；缓存/指标/规则路由用的都是原话（见 server.py）。
    """
    t = (text or "").strip()
    if not t:
        return text
    # 自带完整动作的新指令优先于一切：即使它以「再」开头、
    # 看起来像追问，拼上文也会把新话题吃掉。
    if _is_new_command(t):
        return text
    follow = is_followup(t)
    # 「X呢」不改写：X 自带主语，拼接只会帮倒忙。
    # 实测：上一轮「每个城市的订单数」+ 本轮「总额售额呢」
    #   → 拼成「总额售额呢（承接上文：每个城市的订单数）」
    #   → 模型据此按城市分组，返回 16 行"各城市销售额"，
    #     而用户要的是单个总额。
    # 只有「那/这/它 + 呢」这种真省略才需要拼接（它们命中 _ELLIPSIS_HEAD）。
    # 其余「X呢」把 history 交给模型自己判断，比确定性拼接安全。
    if follow and t.endswith("呢") and not _ELLIPSIS_HEAD.match(t):
        return text
    if not follow:
        # 没有上文就没有"承接"可言，原样返回
        if not messages:
            return text
        # 自带两个以上实体（「客户在哪些城市」）说明主语和维度都齐了，
        # 再拿上文当前缀只会污染词法匹配——那是换话题，不是省略。
        if _entity_hits(t) >= 2:
            return text
        if not _looks_elliptical(t):
            return text
    # 找上一轮 user 消息作为主题。
    # 注意：消息列表里通常已经包含当前这条，要跳过它（实测踩过：
    # 不跳过的话找到的是自己，改写成 "那广州呢（承接上文：那广州呢）"。
    prev = None
    cur = t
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
    if follow:
        return "%s（承接上文：%s）" % (text, prev[:60])
    # 省略式：上文当前缀，语气词/问号收尾去掉，拼成一句完整问题
    base = prev[:80].rstrip("？?。.!！ ")
    return "%s，%s" % (base, t)
