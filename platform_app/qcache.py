# -*- coding: utf-8 -*-
"""查询知识库与缓存。

解决的问题：同一句问题每次都要走完整链路（决策→选表→生成SQL→执行，约 7 秒）。
沉淀过的查询应直接命中，跳过 LLM。

## scope（权限范围）语义（2026-11-26 P0-3c / T25）

缓存行的 `scope` 列存**权限范围摘要**，由调用方用
`qcache.authz_scope_hash(role)` 生成（role + 可查库 + 行级过滤"-" + 租户"-"）。
qcache 本身把 scope 当不透明键：同一摘要才命中；权限配置变化 ⇒ 摘要变 ⇒
旧缓存自然失效。行级过滤/租户在本平台无实体，摘要里显式 `-`，缺口登记在文档。

## 三层匹配（按可靠度排序，全部零误判）

  第1层  SQL 指纹精确匹配
         同义改写的问题在 LLM 那端往往生成同一条 SQL，
         指纹相同就是同一个问题——这是确定性判断，不需要猜。
  第2层  同义归一后精确匹配
         把「总数/几个/多少条」归一成「多少」，「商品/产品」归一成「商品」。
  第3层  不命中 → 走 LLM
         宁可慢 7 秒，也不给错答案。

## 为什么删掉了模糊匹配（重要）

第一版用编辑距离相似度 >= 0.82 判定命中。实测 10 题：

    正确率仅 10%，5 题误命中
    「一共有多少个订单」命中了「有多少个客户」的 SQL
    返回 18（品牌数）当作订单数

对比四个方案：

    方案                     正确率    耗时
    A 相似度（原实现）         10%     <1ms
    B 相似度+实体校验          60%     <1ms
    C LLM rerank              50%     2883ms
    D SQL能力对齐              40%     <1ms
    E 同义归一+精确            80%     <1ms

结论：rerank 在这里是错的选择——它是对「文档相关性」训练的，
不是对「是不是同一条 SQL」训练的，正确率比规则还低，还慢 3000 倍。

更重要的判断：**漏命中只是慢，误命中是给错答案**。
用户看到错误数字且浑然不觉，这比慢 7 秒严重得多。
所以宁可漏，不可错。
"""
import hashlib
import json
import os
import re
import sys

# ---------------------------------------------------------------- 归一化

# 口语噪音：不影响语义
# 只删真正无意义的词。「多少」「总数」不能删——
# 删了会让「有多少订单」和「订单明细」傻傻分不清（实测踩过）。
_NOISE = re.compile(
    r"(请问|麻烦|帮我|帮忙|我想知道|告诉一下|一下|"
    r"查查|查一下|查询|统计|看看|看一下|给我|请|谢了|"
    r"分别是|是哪些|分别|下的|上的|中的|的|了|呢|吗|吧|啊|呀)")
_PUNCT = re.compile(r"[\s\u3000,，。.？?！!、;；:：\"\'（）()\[\]【】]+")

# 同义词归一：把不同说法映射成标准词。
# 只做「确定等价」的替换——不确定的一律不动，避免造出新的误判。
# 同义词归一：把不同说法映射成同一个标准形式。
# 原则：只做「确定等价」的替换，不确定的一律不动（避免造出新误判）。
_SYNONYMS = [
    # 数量表达：各种问"多少个"的方式统一成 ">数量<"
    (("一共有多少", "总共有多少", "有多少", "数量是多少", "总数是多少",
      "总量是多少", "总共多少", "总共有"), ">数量<"),
    (("多少个", "多少条", "多少笔", "多少单", "多少次", "多少位", "几个"), ">数量<"),
    (("总数", "总量", "数量"), ">数量<"),
    # 量词：跟在数量占位符后面的「个/条/笔」要吃掉，否则「>数量<个订单」和「>数量<订单」不一致
    ((">数量<个", ">数量<条", ">数量<笔", ">数量<单", ">数量<次", ">数量<位"), ">数量<"),
    # 实体同义
    (("商品", "产品", "货品"), "商品"),
    (("客户", "用户", "顾客", "买家"), "客户"),
    (("评价", "评论"), "评价"),
    (("评分", "得分", "分数"), "评分"),
    (("销售额", "销售金额", "营业额", "交易额"), "销售额"),
    (("退款", "退货", "售后"), "退款"),
    (("快递公司", "物流公司", "快递", "物流"), "快递"),
    (("下单", "购买", "买"), "下单"),
    # 排序表达
    (("最高的前", "排名前", "前几名", "最多的前", "最高前"), ">前n<"),
]


def normalize(q):
    """基础归一化：去标点、去口语词。"""
    t = (q or "").strip().lower()
    t = _PUNCT.sub("", t)
    t = _NOISE.sub("", t)
    return t


# 业务实体词表：只认这些（可扩展）。
# 关键认知：不需要理解整句话，只需要抽出"问的是哪个实体"。
ENTITIES = [
    ("订单", ("订单", "单量", "单数")),
    ("客户", ("客户", "用户", "顾客", "买家", "会员")),
    ("商品", ("商品", "产品", "货品", "sku")),
    ("评价", ("评价", "评论")),
    ("评分", ("评分", "得分")),
    ("退款", ("退款", "退货", "售后")),
    ("销售额", ("销售额", "营业额", "交易额", "销售金额")),
    ("城市", ("城市", "地区")),
    ("省份", ("省份", "省")),
    ("分类", ("分类", "类目", "品类")),
    ("品牌", ("品牌",)),
    ("快递", ("快递", "物流", "发货")),
    ("支付", ("支付", "付款")),
    ("仓库", ("仓库", "库存")),
    ("供应商", ("供应商",)),
]


def _features(q):
    """抽特征：实体集合 + 数量意图 + 排序意图。与语序无关。"""
    t = normalize(q)
    ents = set()
    for canon, variants in ENTITIES:
        for v in variants:
            if v in t:
                ents.add(canon)
                break
    # 「客户数」「订单数」这类以「数」结尾的说法也算数量意图。
    # 加之前实测：「深圳客户数」和「深圳的客户数量」归不成同一个特征，白白漏命中。
    has_count = bool(re.search(
        r"(多少|几|数量|总数|总量|几个|一共|总共|合计|总和|平均|数$)", t))
    has_rank = bool(re.search(r"(最高|最低|最多|最少|最大|最小|排名|排行|前\d|top)", t))
    return ents, has_count, has_rank


_TIME_RX = re.compile(
    r"\d{4}\s*年(?:\s*\d{1,2}\s*月)?|\d{1,2}\s*月|\d{1,3}\s*(?:天|日|周)|最近\s*\d+\s*天")


def _time_values(q):
    """抽时间值（2026年1月 / 6月 / 最近7天）。

    为什么必须进特征：normalize_syn 只抽中文残片，数字会被丢掉，
    导致「2026年1月」和「2026年2月」归一成同一个 key，跨月命中缓存
    返回另一个月的数字（实测 1 月 5 单 / 2 月 4 单，缓存返回 5）。
    """
    t = normalize(q)
    return {re.sub(r"\s+", "", x) for x in _TIME_RX.findall(t)}


_SALES_ITEM_RX = re.compile(r"(销量|卖了多少|卖得|卖的最|卖最多|卖出|件数|销售数量)")
_SALES_ORDER_RX = re.compile(r"(销售额|成交额|营业额|实付|销售金额)")
_RELATIVE_RX = re.compile(r"(最近|近\d|本月|这个月|上月|今年|去年|近一|近半|近三)")
_TIME_SQL_RX = re.compile(
    r"(ORDER_TIME|PAY_TIME|APPLY_TIME|FINISH_TIME|CREATED_AT|DATE_SUB|DATE_ADD|"
    r"INTERVAL|NOW\s*\(|BETWEEN|>=|<=|>|<)", re.I)


def cache_eligible(question, sql):
    """缓存准入：拒绝“能跑但口径明显不对”的 SQL。

    背景（2026-11-19 实测）：「最近什么产品卖的最多」生成/缓存了
    `03_dim_product GROUP BY product_name COUNT(*)`——数的是商品行数，
    没有销量事实表、也没有“最近”时间过滤；之后缓存命中直接返回
    “团队验收商品 18”。命中就跳过 FAQ/LLM，所以必须在**沉淀前**拦住。

    返回 (eligible, reason)。宁可漏缓存（慢几秒），不可缓存错答案。
    """
    q = (question or "").strip()
    s = (sql or "")
    up = s.upper()
    has_item = "05_FACT_ORDER_ITEM" in up
    has_order = "04_FACT_ORDER" in up
    needs_item = bool(_SALES_ITEM_RX.search(q))
    needs_order = bool(_SALES_ORDER_RX.search(q))

    if needs_item and not has_item:
        return False, "sales_question_without_item_fact"
    if (needs_item or needs_order) and not (has_item or has_order):
        return False, "sales_question_without_fact_table"
    if ("产品" in q or "商品" in q) and (needs_item or needs_order) and not has_item:
        return False, "product_sales_without_item_fact"
    if _RELATIVE_RX.search(q) and not _TIME_SQL_RX.search(s):
        return False, "relative_time_without_time_filter"
    if _RELATIVE_RX.search(q) and re.search(
            r"(NOW\s*\(|CURDATE|CURRENT_DATE)", s, re.I) \
            and not re.search(r"MAX\s*\(\s*(ORDER_TIME|PAY_TIME|APPLY_TIME|FINISH_TIME|CREATED_AT)",
                              s, re.I):
        return False, "relative_time_not_anchored_to_data"
    return True, ""


def normalize_syn(q):
    """把问题压成一个与语序无关的特征串。

    不做字符串替换（那会越改越乱，实测三次都失败），
    而是只抽四样东西：
      1. 实体（订单/客户/商品…）
      2. 是不是问数量
      3. 是不是问排序/极值
      4. **具体值**（深圳/广州/罗技…）——2026-11-18 补

    前三样只说明"问什么类别"，说明不了"问的是哪一个"。
    实测：只抽前三样时，「深圳有多少订单」和「广州有多少订单」都归成
    `#数量|订单`，后者会命中前者的 SQL，静默返回另一个城市的数字。
    加上第 4 样后两者分别是 `#数量|订单|@深圳` / `#数量|订单|@广州`，不再互撞。
    """
    ents, has_count, has_rank = _features(q)
    parts = []
    if has_count:
        parts.append("#数量")
    if has_rank:
        parts.append("#排序")
    parts.extend(sorted(ents))
    parts.extend("@" + v for v in sorted(_residual(q)))
    parts.extend("@" + v for v in sorted(_time_values(q)))
    # 去重但保持顺序（时间值可能和残片重叠，重复会让同义问法对不上）
    parts = list(dict.fromkeys(parts))
    return "|".join(parts)


# 不承载"问的是哪一个"的词：量词、动词、实体类别词。
# 判定标准不是词性，而是"它在问题里是否指代一个具体的值"——
# 订单/城市 是类别（不影响 WHERE 的取值），深圳/广州 是值（决定 WHERE）。
_GENERIC = set("""
有多少 多少个 多少条 多少笔 多少单 多少次 多少位 多少 几个 几 多少了 数量 数 总数 总量 合计 总和 平均
每个 各个 各 分别 按 的 了 是 在 和 与 及 排行 排名 最高 最低 最多 最少 最大 最小 前 名
订单 客户 商品 产品 货品 用户 顾客 买家 会员 评价 评论 评分 得分 分数 退款 退货 售后
销售额 营业额 交易额 销售金额 城市 地区 省份 省 分类 类目 品类 品牌 快递 物流 发货 支付 付款
仓库 库存 供应商 单量 单数 库里 库 数据库 表 里面 中 里 情况 一下 请 帮我 查 查询 统计 看看
告诉 我 这 那 个 条 笔 单 次 位 怎么样 咋样 都有 所有 全部 整个 全库 一共 总共
""".split())


def _residual(q):
    """抽出问题里的"具体值"：用通用词表做最长匹配切分，剩下的连续片段就是值。

    「深圳有多少订单」→ {深圳}；「每个城市有多少订单」→ {}（没有具体值）。
    宁可多切（多切只会漏命中，代价是慢 7 秒），不可少切（少切会给错答案）。
    """
    out = set()
    # 时间值单独抽成 @2026年1月 特征；这里先把时间词剥掉，
    # 免得残留的「年/月下」让同义问法对不上。
    text = _TIME_RX.sub("", normalize(q))
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        buf = ""
        i, n = 0, len(run)
        while i < n:
            hit = ""
            for L in range(min(4, n - i), 0, -1):
                if run[i:i + L] in _GENERIC:
                    hit = run[i:i + L]
                    break
            if hit:
                if buf:
                    out.add(buf)
                    buf = ""
                i += len(hit)
            else:
                buf += run[i]
                i += 1
        if buf:
            out.add(buf)
    return out


# ---------------------------------------------------------------- SQL 指纹

_SQL_ALIAS = re.compile(r"\s+AS\s+`?[A-Za-z_][A-Za-z0-9_]*`?", re.I)
_SQL_BACKTICK = re.compile(r"`")
_SQL_WS = re.compile(r"\s+")
_SQL_LIMIT = re.compile(r"\s+LIMIT\s+\d+\s*;?\s*$", re.I)


def sql_fingerprint(sql):
    """SQL 指纹：抹掉不影响语义的差异后取 hash。

    抹掉的东西：
      - 反引号 / 多余空白 / 大小写
      - `AS 别名`（别名不影响查什么）
      - 句尾 LIMIT 数字（10 行还是 100 行不影响"问的是什么"）

    保留：表名、列名、WHERE 条件、GROUP BY、ORDER BY、聚合函数。
    这些才决定"这条 SQL 在回答什么问题"。

    为什么用指纹而不是直接比字符串：
    同一个问题，LLM 两次生成的 SQL 可能在别名、空白、LIMIT 上有差异，
    但语义完全一样。指纹能吸收这些噪音。
    """
    s = (sql or "").strip()
    if not s:
        return ""
    s = _SQL_BACKTICK.sub("", s)
    s = _SQL_ALIAS.sub("", s)
    s = _SQL_LIMIT.sub("", s)
    s = _SQL_WS.sub(" ", s).strip().lower()
    s = s.rstrip(";").strip()
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- 表名提取

_TBL_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+`?([A-Za-z0-9_\u4e00-\u9fff]+)`?"
    r"(?:\s*\.\s*`?([A-Za-z0-9_\u4e00-\u9fff]+)`?)?", re.I)


def _tables_of(sql):
    """从 SQL 的 FROM/JOIN 后面取表名。

    不能用通用正则匹配所有 xxx_yyy 形态——会把 receiver_city、order_count 这类
    列名和别名也当表名（实测踩过）。只认 FROM/JOIN 之后的标识符。
    """
    out = set()
    for m in _TBL_RE.finditer(sql or ""):
        a, b = m.group(1), m.group(2)
        name = b if b else a
        if name and name.upper() not in ("SELECT", "WHERE", "GROUP", "ORDER", "LIMIT"):
            out.add(name)
    return sorted(out)


# ---------------------------------------------------------------- 缓存

def _content_fp(path):
    """内容指纹（可验证的数据水位，T26）。

    2026-11-26（P0-3c）从 (mtime,size) 升级为文件字节内容哈希：
    - `touch` 不改内容不再让缓存全废（旧口径的已知漏洞）；
    - 复制/回滚后内容相同即同版本，内容不同必不同版本（可验证）。
    """
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:16]
    except OSError:
        return "-"


def data_version(catalog_dir, db):
    """数据版本 = catalog/_index.json + semantics/<db>.json 的 (mtime, size)。

    为什么用它：e2s 重新导入会重写 catalog，mtime 必然变化；平台和插件是两个
    进程，用文件指纹比让 e2s 反过来写平台库简单得多，也不引入耦合。
    版本变了旧模式就不再命中，让问题重新走一次 LLM 并按新结构沉淀。

    2026-11-24 修：以前只看 _index.json。于是改语义层（口径/状态组）时缓存
    不失效——用户改了「已支付」的口径，缓存里的旧 SQL 照样跑，数字不变。
    现在把语义层文件也并进版本号（缺失按 "-" 处理，不影响老库）。
    """
    if not catalog_dir or not db:
        return ""
    idx = _content_fp(os.path.join(catalog_dir, db, "_index.json"))
    sem = _content_fp(os.path.join(os.path.dirname(catalog_dir), "semantics", db + ".json"))
    # 2026-11-25：语义版本第三段接口径 Registry 的**内容指纹**。
    # 只靠 mtime/size 有漏洞：`touch` 不改内容也会让缓存全废；反过来
    # 复制/回滚之后 mtime 可能相同而内容已经不同。Registry 指纹按内容算，
    # 四类口径（semantics/术语/红线/FAQ）任一变化都会让版本变。
    # 平台本来就是直接 import 插件模块的（见 server.py 的 metrics/api 用法），
    # 这里不新增耦合层；导入失败（裁剪部署）退回 "-"，不影响老库。
    try:
        from plugins.nl2s import semantics_registry as _reg
        reg_fp = _reg.fingerprint(db)
    except Exception:  # noqa: BLE001
        reg_fp = "-"
    return "%s|%s|%s" % (idx, sem, reg_fp)




def authz_scope_hash(role):
    """有效权限范围摘要（V1.1 §4.5 / T25）。

    组成：role + 该角色可查库集合（rbac.allowed_dbs）+ 行级过滤摘要 + 租户。
    本平台现状：RBAC 是"角色→可查库"配置；**行级过滤无实体**（仅 store.py 字面提及），
    租户无实体——这两项显式写 `-` 而不是留空冒充"已覆盖"，并在契约缺口登记。
    权限配置（ROLE_DBS）变化会让摘要变、旧缓存自然失效（缓存自己重建，安全优先）。
    """
    if not role:
        return ""
    try:
        from . import rbac
        dbs = rbac.allowed_dbs(role)
    except Exception:  # noqa: BLE001
        dbs = None
    dbs_key = "*" if dbs is None else "|".join(sorted(dbs))
    blob = "role=%s;dbs=%s;rf=-;tenant=-" % (role, dbs_key)
    return "h" + hashlib.sha1(blob.encode("utf-8")).hexdigest()[:15]


def _default_catalog_dir():
    """没显式传 catalog_dir 时，按 orchestrator 的约定找（和 redlines 同一套）。"""
    try:
        from orchestrator import paths
        return getattr(paths, "CATALOG_DIR", "") or ""
    except Exception:  # noqa: BLE001
        return os.environ.get("CATALOG_DIR") or ""


def tables_fp(catalog_dir, db, tables):
    """按表指纹：这些表的 .md 文件 (mtime,size) 的哈希。

    用途：只改到**无关表**时，用不到那些表的缓存不必作废。
    tables 为空返回 ""（表示"不知道用了哪些表"，退回整库版本号判断）。
    """
    names = sorted(str(t) for t in (tables or []) if str(t))
    if not catalog_dir or not db or not names:
        return ""
    h = hashlib.sha1()
    for t in names:
        fp = _content_fp(os.path.join(catalog_dir, db, t + ".md"))
        h.update(("%s=%s;" % (t, fp)).encode("utf-8"))
    return h.hexdigest()


def _row_tables_fp(row, catalog_dir):
    """按 row 里存的历史表清单，算出"现在"的指纹。"""
    try:
        tabs = json.loads(row.get("tables") or "[]")
    except (ValueError, TypeError):
        tabs = []
    return tables_fp(catalog_dir, row.get("db"), tabs)


class QueryCache(object):
    """基于 query_pattern 表的查询缓存。三层匹配，零模糊。"""

    def __init__(self, store):
        self.store = store

    # ---------- 查 ----------
    def lookup(self, question, db, scope=None, catalog_dir=None):
        """返回 (pattern_row, matched_by)。只做零误判的匹配。

        matched_by 取值：
          "sqlfp"   —— 第1层：生成出相同 SQL（最可靠）
          "syn"     —— 第2层：同义归一后完全相同
          "exact"   —— 第2层：原始归一后完全相同
        不命中返回 (None, None)。

        scope / catalog_dir 给定时：只认同角色、同数据版本的模式。
        升级后老数据 scope 为空，会被当成不命中——缓存自己会重建，安全优先。
        """
        norm = normalize(question)
        if not norm:
            return None, None
        nsyn = normalize_syn(question)
        rows = self.store.list_query_patterns(db, include_stale=False, scope=scope)
        if catalog_dir:
            # 2026-11-24：版本不符时再看"这条 SQL 用到的表"变没变。
            # 只改到别的表，不该把它一起作废（小库无所谓，表多了心疼）。
            cur = data_version(catalog_dir, db)
            kept = []
            for r in rows:
                if (r.get("data_version") or "") == cur:
                    kept.append(r)
                    continue
                fp = _row_tables_fp(r, catalog_dir)
                if fp and fp == (r.get("tables_fp") or ""):
                    kept.append(r)
            rows = kept
        if not rows:
            return None, None

        # 第2层-b：原始归一精确（最快最严）
        for r in rows:
            if (r.get("question_norm") or "") == norm:
                return r, "exact"

        # 第2层-a：同义归一精确
        if nsyn:
            for r in rows:
                qn = r.get("question_norm") or ""
                if not qn:
                    continue
                # 注意：库里存的是原始归一，这里要现算同义归一
                if normalize_syn(r.get("question") or qn) == nsyn:
                    return r, "syn"
        return None, None

    def lookup_by_sql(self, sql, db):
        """第1层：用生成的 SQL 指纹反查。

        使用场景：LLM 已经生成了一条 SQL，执行前先看知识库里有没有同指纹的，
        有就直接用（省掉执行验证的成本差别不大，但能复用已验证的语句）。
        """
        fp = sql_fingerprint(sql)
        if not fp:
            return None, None
        rows = self.store.list_query_patterns(db, include_stale=False)
        for r in rows:
            if sql_fingerprint(r.get("sql_text") or "") == fp:
                return r, "sqlfp"
        return None, None

    # ---------- 记 ----------
    def record_hit(self, pattern, user_id, ok, saved_ms, matched_by):
        self.store.bump_pattern(pattern["id"], ok)
        self.store.add_cache_event(user_id, pattern["id"], pattern["question"],
                                   matched_by, ok, saved_ms)

    def invalidate(self, pattern_id, reason=""):
        """SQL 执行失败 -> 标记失效，不再命中。"""
        self.store.mark_pattern_stale(pattern_id)

    # ---------- 沉淀 ----------
    def audit_ineligible(self, limit=100000):
        """启动审计：把已沉淀但口径明显可疑的模式标记 stale（返回条数）。

        只做“确定错”的规则（销量问题没有事实表/相对时间没有时间过滤），
        不猜业务口径；宁可多留几条慢路径，不误删正常模式。
        """
        n = 0
        try:
            rows = self.store.list_query_patterns(include_stale=False, limit=limit)
        except Exception:  # noqa: BLE001
            return 0
        for r in rows:
            ok, why = cache_eligible(r.get("question") or "", r.get("sql_text") or "")
            if ok:
                continue
            try:
                self.invalidate(r.get("id"), "semantic_audit: " + why)
            except Exception:  # noqa: BLE001
                continue
            n += 1
            sys.stderr.write("[cache-audit] stale #%s %s\n"
                             % (r.get("id"), (r.get("question") or "")[:40]))
        return n

    def harvest(self, question, db, sql_text, plugin="nl2s", verified=False,
                creator="", data_version="", scope="", catalog_dir=None):
        """把一次成功的查询存进知识库。返回 pattern_id（已存在则返回原 id）。

        去重规则（按可靠度）：
          1. 同 db + 同 SQL 指纹  -> 已存在，复用（不同问法查同一件事）
          2. 同 db + 同归一问题    -> 已存在，复用
        版本或角色变了不算重复：交给 add_query_pattern 走更新，让 SQL 跟上数据。
        """
        norm = normalize(question)
        if not norm or not sql_text:
            return None
        fp = sql_fingerprint(sql_text)

        def same_ctx(row):
            return ((row.get("data_version") or "") == (data_version or "")
                    and (row.get("scope") or "") == (scope or ""))

        # 1 同 SQL 指纹：不同问法查同一件事，合并（不产生重复条目）
        existing, _how = self.lookup_by_sql(sql_text, db)
        if existing and same_ctx(existing):
            return existing.get("id")

        # 2 同归一问题（同角色，唯一键含 scope）
        existing = self.store.get_pattern_by_norm(norm, db, scope=scope)
        if existing and same_ctx(existing):
            return existing.get("id")

        tabs = _tables_of(sql_text)
        tfp = tables_fp(catalog_dir or _default_catalog_dir(), db, tabs)
        return self.store.add_query_pattern(
            question, norm, db, sql_text, tabs,
            plugin, verified, creator, fp,
            data_version=data_version, scope=scope, tables_fp=tfp)