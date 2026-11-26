# -*- coding: utf-8 -*-
"""指标语义层：把「口径」从 prompt 里拿出来，变成可执行、可测试的配置。

为什么要有这一层
----------------
改之前，口径只写在 prompt 文本里（`prompt_builder` 把 glossary 的 formula 塞进
提示词），模型看不看、怎么理解全靠它自己。实测踩过：同一句「6 月销售额」，
按明细汇总算出 19114，按订单实付算出 15284——差 3830 正好是优惠额。

现在：**指标 = 唯一公式 + 固定过滤 + 允许的维度**，程序拼 SQL，模型不参与。

匹配规则（全部确定性，不调 LLM）
------------------------------
  1. 指标：同义词最长匹配；两个指标并列最长 -> 判为歧义，回退 LLM
  2. 维度序列：出现「每个/各/按/分/排行…」+ 维度词 -> GROUP BY
  3. 过滤：问题里出现某维度的具体取值（深圳/Apple/金卡）-> WHERE = '值'
  4. 时间：「6月」「上月」「最近7天」-> 基于**数据截止日**，不是 CURDATE()
     （业务库多是历史快照，用 CURDATE() 会返回空——这是陷阱检测里的第 8 条）

安全边界
--------
只要用户要的维度/过滤不在该指标允许范围内（例如「各品牌的退款金额」），
**不猜、不降级成总数**，直接返回 skip 让上层回退到 LLM。
猜错的代价是给出一个看起来对的错数字，比慢 7 秒严重得多。
"""
import datetime
import json
import os
import re

from . import semantics_registry as _registry

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.dirname(os.path.dirname(_HERE))       # agent-plugins/
DEFAULT_DIR = os.environ.get("SEMANTICS_DIR") or os.path.join(
    _AGENT_ROOT, "data", "semantics")

_CACHE = {}
_ANCHOR = {}

# 2026-11-26（P0-3b，V1.1 §4.4 明确批准的行为变更）：
#   raw              默认/旧基线：直读 data/semantics/<db>.json；
#   compiled         灰度：approved 指标走版本化编译产物，未批准指标回落 raw
#                    （双源过渡，V1.1 §4.4 "先灰度 1–2 个指标"）；
#   compiled-strict  目标态：只有 approved 能进快路径，其余 skip 回退 LLM。
# 产物过期（registry_version != 当前内容指纹）时一律回落 raw——宁用旧基线，
# 不吃陈旧口径。回滚：环境变量回 raw（或删产物）。
METRICS_SOURCE_ENV = "NL2S_METRICS_SOURCE"
_METRICS_SOURCES = ("raw", "compiled", "compiled-strict")


def metrics_source():
    """当前快路径口径来源模式（默认 raw）。"""
    v = (os.environ.get(METRICS_SOURCE_ENV) or "raw").strip().lower()
    return v if v in _METRICS_SOURCES else "raw"


def _compiled_path(db, semantics_dir=None):
    if semantics_dir:
        return os.path.join(semantics_dir, "compiled", db + ".json")
    return os.path.join(_registry.COMPILED_DIR, db + ".json")


def _compiled_view(db, semantics_dir=None):
    """approved 指标的编译视图；缺失/过期/损坏返回 None（调用方回落 raw）。"""
    try:
        with open(_compiled_path(db, semantics_dir), encoding="utf-8") as f:
            art = json.load(f)
    except (OSError, ValueError):
        return None
    if art.get("registry_version") != _registry.fingerprint(db):
        return None          # 产物过期：不吃陈旧口径
    if str(art.get("db") or "") != str(db):
        return None
    art["_dims"] = {d["key"]: d for d in art.get("dimensions") or []}
    art["_metrics"] = {m["key"]: m for m in art.get("metrics") or []}
    return art

_SERIES_MARKERS = ("每个", "各", "按", "分", "分别", "不同", "哪些", "排名", "排行",
                   "top", "前几", "前 5", "前5")
_CJK = re.compile(r"[\u4e00-\u9fff]+")

# 语义层目前不支持的时间表达。**必须显式拒绝**，不能当没看见——
# 否则「上季度销售额」会被当成全时段总额返回，用户看到一个像对的错数字。
# 这份关键字表在解析之前先扫一遍：像「去年第一季度」这种句子里既有可解析的
# 「去年」又有不支持的「季度」，先解析会丢掉后半段，所以必须先拒绝。
_TIME_UNSUPPORTED = ("季度", "半年", "财年",
                     "本周", "这周", "上周", "下周", "上个星期", "下个星期",
                     "月初", "月底", "月末", "年初", "年底", "年末",
                     "上旬", "中旬", "下旬",
                     "近三个月", "近半年", "近一年", "近两年",
                     "同比", "环比", "上年同期", "去年同期",
                     "今天", "昨天", "前天", "明天", "后天", "本日", "当日",
                     "前年", "明年", "后年", "下一年", "下个月", "下月")

# 解析失败之后才启用：句子里确实有更复杂/未支持的时间语义时，必须 skip 回退 LLM，
# 绝不能把「最近一周 / 过去半年 / 2026-Q1 / 3号」当成全时段。
# 这里只放"解析器没接住"的形态，所以宁可宽一点——误判的代价只是回退 LLM。
_TIME_CONTEXT_RX = (
    re.compile(r"(?:上|下|本|这|那|次|第[一二三四1-4])?\s*(?:个)?\s*季度"),
    re.compile(r"(?:上|下|本|这)?\s*半年"),
    re.compile(r"(?:最近|近|过去|前|往后)\s*[一二三四五六七八九十百两半几]+\s*"
               r"(?:个)?\s*(?:天|日|周|星期|礼拜|月|年|季度)"),
    re.compile(r"(?:最近|近|过去|前)\s*\d{1,3}\s*(?:个)?\s*(?:小时|钟头)"),
    re.compile(r"(?<!\d)\d{4}\s*年"),
    re.compile(r"(?<!\d)\d{4}\s*[-/.]\s*\d{1,2}"),
    re.compile(r"(?<!\d)\d{1,2}\s*月份?"),
    re.compile(r"(?<!\d)\d{1,2}\s*[日号]"),
    re.compile(r"(?:上|下|本|这|那)\s*(?:个)?\s*月"),
    re.compile(r"(?:上|下)\s*个?\s*(?:星期|礼拜|周)"),
    re.compile(r"星期[一二三四五六日天\d]|周[一二三四五六日天]"),
    re.compile(r"(?:本|上|去|今)?\s*年度"),
    re.compile(r"第\s*\d{1,2}\s*(?:周|天|月|日|季度)"),
    re.compile(r"(?:今|明|昨|前|后)天"),
    re.compile(r"(?<!\d)\d{1,2}\s*[点时]"),
)

# 不支持的计算方式。命中了就回退 LLM，不要用「总和」冒充「平均/最高/占比」。
_OP_UNSUPPORTED = ("平均", "占比", "比例", "同比", "环比", "增长", "下降", "最大",
                   "最小", "最高", "最低", "最多", "最少", "中位数", "累计", "累计到")


# ---------------------------------------------------------------- 加载
def path_for(db, semantics_dir=None):
    return os.path.join(semantics_dir or DEFAULT_DIR, "%s.json" % db)


def list_dbs(semantics_dir=None):
    """有哪些库配了语义层。平台前置路由用它决定候选库。

    跳过下划线开头的文件（模板/草稿），否则 `_template.json` 会被当成一个真库，
    和真实库一起产生假歧义（实测踩过）。
    """
    d = semantics_dir or DEFAULT_DIR
    try:
        return sorted(f[:-5] for f in os.listdir(d)
                      if f.endswith(".json") and not f.startswith("_"))
    except OSError:
        return []


def load(db, semantics_dir=None):
    """读并预处理语义配置。文件不存在返回 None（不报错，走原链路）。"""
    p = path_for(db, semantics_dir)
    key = (os.path.abspath(p), os.path.getmtime(p) if os.path.exists(p) else 0)
    if key in _CACHE:
        return _CACHE[key]
    try:
        with open(p, encoding="utf-8") as f:
            sem = json.load(f)
    except (OSError, ValueError):
        _CACHE[key] = None
        return None
    sem["_dims"] = {d["key"]: d for d in sem.get("dimensions") or []}
    sem["_metrics"] = {m["key"]: m for m in sem.get("metrics") or []}
    # 文件名和 db 字段必须一致，否则拼出来的 SQL 会打到错库
    if str(sem.get("db") or "") != str(db):
        _CACHE[key] = None
        return None
    _CACHE[key] = sem
    return sem


_PH_STATUS_RE = re.compile(r"\{status:([a-z][a-z0-9_]*)\}")
_PH_ANY_RE = re.compile(r"\{[^{}]*\}")


def _resolve_filter(f, sem):
    """把 {status:paid} 展开成 ('completed','shipped','refunded')。

    只认小写组名。拼错的占位符（{status:CLOSED} / {status_group:closed}）
    必须显式报错，不能原样留在 SQL 里——那会变成 MySQL 1064 或恒假条件。
    """
    def rep(m):
        vals = (sem.get("status_groups") or {}).get(m.group(1))
        if not vals:
            raise ValueError("未定义的状态组：%s" % m.group(1))
        return "(" + ", ".join("'%s'" % str(v).replace("'", "''") for v in vals) + ")"
    out = _PH_STATUS_RE.sub(rep, f)
    bad = _PH_ANY_RE.findall(out or "")
    if bad:
        raise ValueError("无法解析的占位符：%s（只支持 {status:<小写组名>}）"
                         % "/".join(bad))
    return out


# ---------------------------------------------------------------- 匹配
def match_metric(question, sem):
    """返回 (metric, 命中的同义词)。歧义或没命中返回 (None, 原因)。"""
    q = (question or "").lower()
    best_len, best, best_term = 0, [], ""
    for m in sem.get("metrics") or []:
        hit, term = 0, ""
        for s in (m.get("synonyms") or []):
            if s.lower() in q and len(s) > hit:
                hit, term = len(s), s
        if not hit:
            continue
        if hit > best_len:
            best_len, best, best_term = hit, [m], term
        elif hit == best_len:
            best.append(m)
    if not best:
        return None, "没有命中任何指标"
    if len(best) > 1:
        return None, "指标歧义：%s" % "/".join(m["key"] for m in best)
    return best[0], best_term


def _dim_mentioned(question, dim):
    return any(s in question for s in (dim.get("synonyms") or []))


def _is_ratio_metric(metric):
    """指标口径本身就是比值（含除法或 AVG），「平均」只是冗余修饰。"""
    expr = (metric.get("expr") or "").upper()
    return "/" in expr or "AVG(" in expr


def detect_series(question, sem, metric):
    """哪些维度需要 GROUP BY。不在指标允许范围里的维度会原样返回，由上层拒绝。"""
    out = []
    if not any(mk in question for mk in _SERIES_MARKERS):
        return out
    allowed = set(metric.get("dims") or [])
    for d in sem.get("dimensions") or []:
        if _dim_mentioned(question, d):
            out.append((d, d["key"] in allowed))
    return out


_SERIES_TAIL_CHARS = 6

# 标记词后紧跟这些字时，说明它只是普通词的一部分（分析 / 按照 / 分开…），
# 不是「分组」的意思。不加这层，「分析各城市的销售额」会被误判成未知维度。
_MARKER_TAIL_STOP = {"分": "析别解开类组配期成", "按": "照时下"}

# 从片段里切出名词：遇到这些字说明维度词已经结束（「快递公司发货」→「快递公司」）
_NOUN_CUT = re.compile(r"[的看发卖有是来统计均平按和与及]")


def _dim_words(sem):
    words = []
    for d in sem.get("dimensions") or []:
        for w in [d.get("name") or ""] + list(d.get("synonyms") or []):
            if w:
                words.append(w)
    return sorted(set(words), key=len, reverse=True)


def detect_unknown_series(question, sem):
    """「各/每个/按/分 X」里的 X 不属于任何已配置维度时，返回该片段。

    为什么必须拦：X 不认识时 detect_series 返回空，指标仍会渲染成全局汇总，
    SQL 能跑通但答非所问。实测「各个快递公司发货了多少单」被 order_count 命中，
    拼出一条没有 GROUP BY 的 SQL，返回全库订单总数——执行成功，结果完全错。

    实现：先把已知维度词替换成占位符，再看标记词后面紧跟的片段；
    紧跟占位符说明这是「各品牌」这类合法问法，放过。
    """
    if not any(mk in question for mk in _SERIES_MARKERS):
        return ""
    masked = question
    for w in _dim_words(sem):
        masked = masked.replace(w, "\u00a7")
    for mk in _SERIES_MARKERS:
        stops = _MARKER_TAIL_STOP.get(mk, "")
        for m in re.finditer(re.escape(mk), masked):
            tail = masked[m.end():m.end() + _SERIES_TAIL_CHARS].lstrip("个")
            if tail[:1] and tail[0] in stops:
                continue
            # 太短（「按一下」）或紧跟维度占位符（「各§的销量」）都不算未知名词
            if len(tail) < 2 or "\u00a7" in tail[:2]:
                continue
            noun = _NOUN_CUT.split(tail.replace("\u00a7", ""))[0]
            return noun or tail.replace("\u00a7", "")
    return ""


def _value_in(question, value):
    """取值是否出现在问题里。

    中文按子串匹配；纯 ASCII（app / Apple / h5）必须按词边界匹配，
    否则「Apple 的销售额」会被 channel='app' 抢走（实测踩过）。
    """
    if re.match(r"^[A-Za-z0-9_]+$", value or ""):
        return bool(re.search(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])"
                              % re.escape(value), question or "", re.I))
    return value in (question or "")


def detect_filters(question, sem, metric):
    """问题里出现的具体取值 -> [(dim, [values], allowed)]。

    同一维度的多个值必须合并成 IN，不能各自 AND：实测「北京和上海的销售额」
    被拼成 `city='北京' AND city='上海'` → 恒假 → 静默返回 0.0。
    先按"最长值优先"排，避免「上海」被当成「上海某区」的前缀；
    城市和省份重名时（上海/北京/天津/重庆），没有「省」字就优先按城市。
    """
    want_province = ("省" in question) or ("省份" in question)
    hits = []
    for d in sem.get("dimensions") or []:
        for v in d.get("values") or []:
            if v and _value_in(question, v):
                hits.append((d, v, d["key"] in set(metric.get("dims") or [])))
    # 同一段文字被多个维度命中（上海既是城市也是省份）：留城市，除非明说要省
    hits.sort(key=lambda x: -len(x[1]))
    kept = []
    for d, v, ok in hits:
        if any(v == v2 and d2["key"] == "city" and d["key"] == "province" and not want_province
               for d2, v2, _ in kept):
            continue
        if any(d["key"] == d2["key"] and v == v2 for d2, v2, _ in kept):
            continue
        kept.append((d, v, ok))

    # 按维度归并：同维度多值 -> IN (...) 的候选
    grouped, index = [], {}
    for d, v, ok in kept:
        k = d["key"]
        if k in index:
            grouped[index[k]][1].append(v)
        else:
            index[k] = len(grouped)
            grouped.append([d, [v], ok])
    return [(d, vals, ok) for d, vals, ok in grouped]


# ---------------------------------------------------------------- 口径冲突
# 指标自身 filters 里"某列只能取哪些值"的约束。用户又按同一列过滤时必须检查交集，
# 否则会拼出 `status IN (paid 组) AND status='cancelled'` 这种恒假 SQL，
# 执行成功返回 0.0 —— 比报错更像"正确结果"（审计 P0-2）。
_FILTER_IN_GROUP_RE = re.compile(
    r"^\s*([A-Za-z_][\w.]*)\s+IN\s+\{status:([a-z_]+)\}\s*$", re.I)
_FILTER_IN_LIST_RE = re.compile(
    r"^\s*([A-Za-z_][\w.]*)\s+IN\s*\(([^)]*)\)\s*$", re.I)
_FILTER_EQ_RE = re.compile(
    r"^\s*([A-Za-z_][\w.]*)\s*=\s*('(?:[^'\\]|\\.)*'|\d+)\s*$")


def _norm_col(expr):
    return re.sub(r"[`\s]", "", str(expr or "")).lower()


def _same_column(a, b):
    """两个列引用是否指同一列。允许一边带表别名、一边不带。"""
    na, nb = _norm_col(a), _norm_col(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = na.split("."), nb.split(".")
    return ta[-1] == tb[-1] and (len(ta) == 1 or len(tb) == 1)


def _metric_constraints(metric, sem):
    """{列: 允许取值集合}，从指标固定 filters 里解析出来。"""
    out = {}
    groups = sem.get("status_groups") or {}
    for f in (metric.get("filters") or []):
        s = str(f or "").strip()
        m = _FILTER_IN_GROUP_RE.match(s)
        if m:
            vals = groups.get(m.group(2))
            if vals:
                out[_norm_col(m.group(1))] = {str(v) for v in vals}
            continue
        m = _FILTER_IN_LIST_RE.match(s)
        if m:
            vals = {v.strip().strip("'\"") for v in m.group(2).split(",") if v.strip()}
            if vals:
                out[_norm_col(m.group(1))] = vals
            continue
        m = _FILTER_EQ_RE.match(s)
        if m:
            lit = m.group(2).strip()
            if lit[:1] in ("'", '"'):
                out[_norm_col(m.group(1))] = {lit[1:-1]}
    return out


def _filter_conflict(filters, metric, sem):
    """用户过滤与指标口径是否矛盾。矛盾返回原因，否则 None。"""
    cons = _metric_constraints(metric, sem)
    if not cons:
        return None
    for d, vals in filters:
        for col, allowed in cons.items():
            if not _same_column(d.get("expr"), col):
                continue
            bad = [v for v in vals if str(v) not in allowed]
            if bad:
                return ("过滤条件 %s=%s 与指标 %s 的口径冲突（该指标口径只含 %s），"
                        "拒绝返回 0 冒充结果"
                        % (d["key"], "/".join(bad), metric["key"],
                           "/".join(sorted(allowed)[:8])))
    return None


# ---------------------------------------------------------------- 实体词守卫
# 噪音表与 empty_repair.suspicious_total 保持同一张（metrics 刻意零依赖，
# 不 import empty_repair/db，改动两处请同步）。
# 维度词（品牌/城市/渠道…）也在噪音里：「各品牌销售额」是合法的 GROUP BY。
_LEFTOVER_NOISE_RX = re.compile(
    # 交替顺序必须是「先长后短」：单字动词放在最后，
    # 否则「查一下」会先被单字"查"吃掉、残留"一下"误触发守卫（实测踩过）
    r"(按照|根据|通过|针对|比较|较|偏|太|挺|很|非常|特别|稍微|略|有点"
    r"|平均|占比|比例|同比|环比|增长|下降|最高|最低|最大|最小|最多|最少|中位数"
    r"|总共|一共|所有|全部|截至|累计|卖了多少|卖了|卖出|销量|销售额|销售金额|营业额"
    r"|交易额|金额|花费|花了|消费|收入|成本|利润|多少件|多少个|多少条|多少笔|多少单"
    r"|多少位|多少次|多少|什么|几个|几件|几条|数量|总数|总量|订单数|客户数|件数|笔数"
    r"|订单|商品|客户|用户|会员|产品|货品"
    r"|品牌|品类|类目|分类|渠道|城市|地区|省份|月份|状态|等级|性别|评分|评价|退款|售后|库存|单价|价格"
    r"|每个|各|按|分|分别|不同|哪些|排名|排行|top|前[0-9]+|最近|近|现在|目前|当前"
    r"|上?个?月|本?月|上?个?年|今年|去年|年度|本月|上月|日|天|周|季度"
    r"|是多少|是什么|情况|数据|统计|查询|看看|看一下|查一下|请问|麻烦|帮我|帮忙|告诉"
    r"|从|把|跟|和|与|对"
    r"|的|了|呢|吗|吧|啊|呀|件|个|条|笔|单|位|元|块钱|款"
    r"|有|下|这|那"
    r"|看|查|问|说|聊|谈|做)", re.I)


def _covered_by_dims(left, sem):
    """leftover 实体词是否被任何维度的取值/叫法覆盖（规范化的双向包含）。"""
    left = re.sub(r"\s+", "", str(left or "")).lower()
    if not left:
        return True
    for d in sem.get("dimensions") or []:
        cands = list(d.get("values") or []) + list(d.get("synonyms") or [])
        if d.get("label"):
            cands.append(d["label"])
        for c in cands:
            nc = re.sub(r"\s+", "", str(c or "")).lower()
            if nc and len(nc) >= 2 and (nc in left or left in nc):
                return True
    return False


# 问句里剥掉指标/维度/时间噪音后，常残留的虚词、量词、口气字。
# 这些单个字不构成"实体"，不能因为它们在而误杀合法问法（「帮我查下销售额」→「下」）。
_BENIGN_CHARS = set("有下这那的要能会可在是就都也还想请给做去来往把被让对从向"
                    "跟和与及或但而且很太挺更真再又才只仍总几好第析照度本当该")


def _unexplained_entities(left, sem):
    """把 leftover 里能由"维度叫法/取值"解释掉的部分剥掉，返回无法解释的残片。

    为什么要单独做一层：旧的 _covered_by_dims 是"子串包含即算覆盖"，
    「高优先级」里含维度叫法「优先级」就被判成已覆盖，残留的「高」=
    优先级取值 high 被静默丢掉 → 返回全库总数（审计 P0-3）。
    这里改成**严格扣除**：扣掉维度词后还剩什么，就说明用户可能问了具体实体。
    """
    rest = re.sub(r"\s+", "", str(left or "")).lower()
    if not rest:
        return ""
    words = []
    for d in sem.get("dimensions") or []:
        for c in (list(d.get("values") or []) + list(d.get("synonyms") or [])
                  + [d.get("label")]):
            nc = re.sub(r"\s+", "", str(c or "")).lower()
            if nc:
                words.append(nc)
    for w in sorted(set(words), key=len, reverse=True):
        rest = rest.replace(w, "")
    return rest


# ---------------------------------------------------------------- 时间
def _source(sem):
    """库级默认数据源：事实表 + 别名 + 时间列。

    为什么放到配置里：之前这里写死 `04_fact_order o` 和 `o.order_time`，
    换个业务（比如工单表 03_fact_ticket）就必须改代码，复用性等于零。
    现在换库只改 semantics JSON，代码不动。
    """
    src = (sem or {}).get("source") or {}
    table = src.get("table") or ""
    alias = src.get("alias") or "t"
    col = src.get("time_column") or ""
    return table, alias, col


def _base_table(metric, sem):
    """指标基表名（metric.base 第一段；缺省回退库级 source）。"""
    b = str((metric or {}).get("base") or "").strip().split()
    if b:
        return b[0].strip("`").split(".")[-1]
    return _source(sem)[0]


def _fanout_dims(sem, metric, used_dims):
    """返回会让订单级 SUM/AVG 重复计数的维度 key。

    原理：`SUM(o.paid_amount)` 的粒度是订单；一旦 JOIN 明细表（1:N），
    同一订单被复制 N 行，SUM 静默偏大（实测虚高 34%）。
    `SUM(oi.line_amount)` 这类**明细行粒度**的表达式不受影响（它本来就按行算）。

    只在"聚合的是基表列 + 维度需要 JOIN 另一张事实表"时报警；
    维表（1:1/N:1）JOIN 不会放大，不报。
    """
    expr = str((metric or {}).get("expr") or "")
    base = str((metric or {}).get("base") or "").strip().split()
    base_alias = base[-1] if base else ""
    if not base_alias:
        return []
    # SUM/AVG(基表别名.列) 才会被放大；COUNT(DISTINCT …) 不会。
    # 用 `[^)]{0,80}` 而不是 `[^()]*`：允许 SUM(COALESCE(o.x,0)) 这种嵌套写法。
    if not re.search(r"\b(?:SUM|AVG)\s*\([^)]{0,80}?\b%s\." % re.escape(base_alias),
                     expr, re.I):
        return []
    out = []
    for d in used_dims or []:
        for k in (d.get("use") or []):
            j = str((sem.get("joins") or {}).get(k) or "")
            m = re.search(r"\bJOIN\s+([`\w.]+)\s+(?:AS\s+)?(\w+)", j, re.I)
            if not m:
                continue
            table = m.group(1).strip("`").split(".")[-1].lower()
            alias = m.group(2)
            if alias == base_alias:
                continue
            if "_fact_" in table or table.startswith("fact_"):
                out.append(d["key"])
                break
    return out


def _can_split_to(sem, old, alt, dims, filters):
    """能否把 old 指标换成 alt（更细粒度）来回答同一问题。"""
    if not alt or alt is old:
        return False
    used = {d["key"] for d in dims} | {d["key"] for d, _ in filters}
    if not used <= set(alt.get("dims") or []):
        return False
    if _base_table(old, sem) != _base_table(alt, sem):
        return False
    if str(old.get("time_expr") or "") != str(alt.get("time_expr") or ""):
        return False
    return True


def _catalog_version(db):
    """数据版本 = catalog/_index.json 的 (mtime, size)。

    和 `platform_app.qcache.data_version` 用同一口径，但这里不能 import 平台层
    （插件不能反向依赖平台），所以各算一份。两边算法一致，值也一致。
    """
    root = os.environ.get("CATALOG_DIR") or os.path.join(
        _AGENT_ROOT, "data", "catalog")
    p = os.path.join(root, db, "_index.json")
    try:
        st = os.stat(p)
        return "%d-%d" % (int(st.st_mtime), st.st_size)
    except OSError:
        return ""


def clear_anchor(db=None):
    """清掉数据截止日缓存。

    导入新数据后必须让锚点失效，否则"本月/上月/最近7天"还按旧日期算，
    错得很有迷惑性（审计 P1 #7）。默认按版本号自动失效，这个函数留给
    "同一天重复导入、mtime 精度不够"的极端场景与运维脚本。
    """
    if db is None:
        _ANCHOR.clear()
    else:
        for k in [k for k in _ANCHOR if k[0] == db]:
            _ANCHOR.pop(k, None)


def anchor(db, sem=None):
    """数据截止日。业务库多半是历史快照，用 CURDATE() 会查到空。

    key 必须带数据版本：以前只用 db 做 key，且**永不过期**。
    重新导入新数据后，平台是常驻进程，"本月销售额"仍按第一次的日期算——
    缓存（qcache）会随 catalog 失效，锚点却不会，两边就错开了（审计 C1）。
    """
    key = (db, _catalog_version(db))
    if key in _ANCHOR:
        return _ANCHOR[key]
    sem = sem if sem is not None else (load(db) or {})
    table, alias, col = _source(sem)
    if not table or not col:
        _ANCHOR[key] = datetime.datetime.now()
        return _ANCHOR[key]
    try:
        from . import db as dbmod
        sql = "SELECT MAX(%s.%s) AS t FROM %s %s" % (alias, col, table, alias)
        rows, _cols, _err = dbmod.execute(sql, db, 1)
        v = (rows or [{}])[0].get("t")
        dt = datetime.datetime.fromisoformat(str(v)) if v else datetime.datetime.now()
    except Exception:  # noqa: BLE001  拿不到就退回今天，不阻断链路
        dt = datetime.datetime.now()
    _ANCHOR[key] = dt
    return dt


def _month_range(y, m):
    start = datetime.date(y, m, 1)
    end = datetime.date(y + (m == 12), (m % 12) + 1, 1)
    return start.isoformat(), end.isoformat()


def _month_start(dt, back=0):
    """dt 所在月再往前 back 个月的月初。back 可以为负（往后）。"""
    y, m = dt.year, dt.month - back
    while m <= 0:
        m += 12
        y -= 1
    while m > 12:
        m -= 12
        y += 1
    return datetime.date(y, m, 1)


def _time_between(column, start, end):
    return "%s >= '%s' AND %s < '%s'" % (column, start, column, end)


def _unsupported_time_reason(question):
    """句子里有没有「解析器接不住」的时间语义。命中返回原文片段，否则 ""。"""
    q = question or ""
    hits = [w for w in _TIME_UNSUPPORTED if w in q]
    if hits:
        return "/".join(hits)
    for rx in _TIME_CONTEXT_RX:
        m = rx.search(q)
        if m:
            return m.group(0)
    return ""


# 最近N天/周/月/年；近N个?月。只认阿拉伯数字——中文数词（近三个月/最近一周）
# 留给 _unsupported_time_reason 拒绝，宁可回退 LLM，也不猜区间。
_T_REL_RE = re.compile(
    r"(?:最近|近|过去)\s*(\d{1,3})\s*(?:个)?\s*(天|日|周|星期|礼拜|个月|月|年)")
# ISO 年月：2026-01 / 2026/1 / 2026.1（后面不能紧跟数字，避免吃掉 2026-011）
_T_ISO_MONTH_RE = re.compile(r"(?<!\d)(\d{4})\s*[-/.]\s*(\d{1,2})(?!\d)")


def detect_time(question, anchor_dt=None, column=""):
    """返回 (SQL 片段, 标签)。解析不了时：

      - 句子里没有时间语义          -> (None, None)
      - 有时间语义但不敢安全解析    -> (None, "为什么不能解析")

    第二个返回值是"拒绝理由"的通道：调用方必须把非空理由转成 skip，
    **绝不能当全时段返回**（「上季度/过去半年/2026-Q1」都会走到这里）。

    时间基准是数据截止日（anchor），不是 CURDATE()：业务库多是历史快照。
    """
    a = anchor_dt or datetime.datetime.now()
    q = question or ""

    # 0) 比"月"更细的日期（2026-01-05 / 1月5日）：语义层只支持到月粒度。
    #    绝不能悄悄退化成整月区间——那是"看起来对的错区间"。
    m = re.search(r"(?<!\d)(\d{4})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})(?!\d)", q)
    if m:
        return None, "%s（具体日期只支持到月粒度）" % m.group(0)
    m = re.search(r"(\d{4}\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]", q)
    if m:
        return None, "%s月%s日（具体日期只支持到月粒度）" % (m.group(2), m.group(3))

    # 1) 相对区间（阿拉伯数字）：最近N天 / 最近N周 / 最近N个月 / 最近N年
    m = _T_REL_RE.search(q)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if n >= 1:
            if unit in ("天", "日"):
                start = (a - datetime.timedelta(days=n - 1)).date()
                end = (a + datetime.timedelta(days=1)).date()
                return (_time_between(column, start.isoformat(), end.isoformat()),
                        "最近%d天" % n)
            if unit in ("周", "星期", "礼拜"):
                start = (a - datetime.timedelta(days=7 * n - 1)).date()
                end = (a + datetime.timedelta(days=1)).date()
                return (_time_between(column, start.isoformat(), end.isoformat()),
                        "最近%d周" % n)
            if unit == "年":
                s = datetime.date(a.year - (n - 1), 1, 1)
                e = datetime.date(a.year + 1, 1, 1)
                return (_time_between(column, s.isoformat(), e.isoformat()),
                        "最近%d年" % n)
            # 月：含本月在内往前 n 个月（自然月边界，不是 30 天）
            s = _month_start(a, n - 1)
            e = _month_start(a, -1)
            return (_time_between(column, s.isoformat(), e.isoformat()),
                    "最近%d个月" % n)

    # 2) 显式年月（ISO 写法）：2026-01
    m = _T_ISO_MONTH_RE.search(q)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            s, e = _month_range(y, mo)
            return (_time_between(column, s, e), "%04d-%02d" % (y, mo))
        return None, "%s-%s 不是有效月份" % (m.group(1), m.group(2))

    # 3) 显式年月（中文写法）：2026年3月 / 3月份
    m = re.search(r"(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月份?", q)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            s, e = _month_range(y, mo)
            return (_time_between(column, s, e), "%d年%d月" % (y, mo))
        return None, "%s年%s月 不是有效月份" % (m.group(1), m.group(2))

    # 4) 本月 / 上月（含口语「当月/这个月」）
    if re.search(r"本月|这个月|当月", q):
        s, e = _month_range(a.year, a.month)
        return _time_between(column, s, e), "本月"
    if re.search(r"上月|上个月", q):
        y, mo = (a.year, a.month - 1) if a.month > 1 else (a.year - 1, 12)
        s, e = _month_range(y, mo)
        return _time_between(column, s, e), "上月"

    # 5) 显式整年：2026年
    m = re.search(r"(?<!\d)(\d{4})\s*年", q)
    if m:
        y = int(m.group(1))
        s = datetime.date(y, 1, 1).isoformat()
        e = datetime.date(y + 1, 1, 1).isoformat()
        return _time_between(column, s, e), "%d年" % y

    # 6) 今年 / 去年（带月份时先按"去年12月"处理，别只返回整年）
    m = re.search(r"(今年|本年度|本年|去年|上年度|上年)\s*(\d{1,2})\s*月份?", q)
    if m:
        cur = m.group(1) in ("今年", "本年度", "本年")
        y = a.year if cur else a.year - 1
        mo = int(m.group(2))
        if 1 <= mo <= 12:
            s, e = _month_range(y, mo)
            return (_time_between(column, s, e),
                    "%s%d月" % (m.group(1), mo))
        return None, "%s%s月 不是有效月份" % (m.group(1), m.group(2))
    if re.search(r"今年|本年度|本年", q):
        s = datetime.date(a.year, 1, 1).isoformat()
        e = datetime.date(a.year + 1, 1, 1).isoformat()
        return _time_between(column, s, e), "今年"
    if re.search(r"去年|上年度|上年", q):
        s = datetime.date(a.year - 1, 1, 1).isoformat()
        e = datetime.date(a.year, 1, 1).isoformat()
        return _time_between(column, s, e), "去年"

    # 7) 裸月份：6月 / 6月份。**用数据截止年的锚点年**，不能推成上一年
    #    （实测踩过：锚点 2026-03 时「6月」被推成 2025-06，静默返回 0）。
    #    但锚点年里的这个月如果还没到（晚于截止月），就无法确定用户指哪一年，
    #    此时拒绝回退 LLM，而不是硬猜一个会返回 0 的区间。
    m = re.search(r"(?<!\d)(\d{1,2})\s*月份?(?!\d)", q)
    if m:
        mo = int(m.group(1))
        if not 1 <= mo <= 12:
            return None, "%s月 不是有效月份" % m.group(1)
        if mo > a.month:
            return None, ("%d月 晚于数据截止月（%d-%02d），无法确定指哪一年"
                          % (mo, a.year, a.month))
        s, e = _month_range(a.year, mo)
        return _time_between(column, s, e), "%d月" % mo

    # 8) 解析不了，但句子里确有更复杂的时间语义 -> 交给上层 skip
    reason = _unsupported_time_reason(q)
    if reason:
        return None, reason
    return None, None


# ---------------------------------------------------------------- 渲染
def render(sem, metric, dims, filters, time_sql, max_rows=100, limit=None):
    """按配置拼 SQL。值全部来自白名单，仍然做一次转义。

    filters: [(dim, [values], allowed)] —— 同维度多值合并成 IN。
    limit:   「前N个」的 N（已按 max_rows 收紧）。为空表示不分页，
             截断检测由 plugin 层用 max_rows+1 探测（见 plugin._run）。
    """
    needed, seen = [], set()
    for k in (metric.get("use") or []):
        if k not in seen:
            seen.add(k); needed.append(k)
    for d in dims:
        for k in (d.get("use") or []):
            if k not in seen:
                seen.add(k); needed.append(k)
    # 过滤用的维度同样需要 JOIN，否则 WHERE p.brand=... 会报 1054
    for d, _vals in filters:
        for k in (d.get("use") or []):
            if k not in seen:
                seen.add(k); needed.append(k)
    joins = [sem["joins"][k] for k in sem.get("join_order") or [] if k in seen]

    where = [_resolve_filter(f, sem) for f in (metric.get("filters") or [])]
    for d, vals in filters:
        vals = [v for v in (vals or []) if v is not None]
        if len(vals) > 1:
            # 同维度多值必须 IN；逐条 AND 会拼出恒假条件，静默返回 0.0
            where.append("%s IN (%s)" % (
                d["expr"],
                ", ".join("'%s'" % str(v).replace("'", "''") for v in vals)))
        elif vals:
            where.append("%s = '%s'" % (d["expr"], str(vals[0]).replace("'", "''")))
    if time_sql:
        where.append(time_sql)

    base = metric.get("base") or "%s %s" % (_source(sem)[0], _source(sem)[1])
    join_sql = (" " + " ".join(joins)) if joins else ""
    w = " AND ".join(where) if where else "1=1"

    if dims:
        cols = ", ".join("%s AS %s" % (d["expr"], d["key"]) for d in dims)
        # GROUP BY 必须用表达式，不能带 AS 别名（MySQL 会报 1064）
        group = ", ".join(d["expr"] for d in dims)
        sql = ("SELECT %s, %s AS value FROM %s%s WHERE %s GROUP BY %s "
               "ORDER BY value DESC" % (cols, metric["expr"], base, join_sql, w, group))
        if limit:
            sql += " LIMIT %d" % int(limit)
    else:
        sql = "SELECT %s AS value FROM %s%s WHERE %s" % (
            metric["expr"], base, join_sql, w)
    return sql


# ---------------------------------------------------------------- 对外入口
def _detect_limit(question):
    """「前 5 个 / top10」-> 原始 N（收紧到 max_rows 由调用方做）。"""
    m = re.search(r"(?:前|top)\s*(\d{1,3})", question or "", re.I)
    if not m:
        return None
    return max(1, int(m.group(1)))


def rank_hits(hits):
    """候选排序：命中的同义词越长越靠前，等长按库名稳定排序。

    hits: [(db, result, matched_len), ...]
    """
    return sorted(hits, key=lambda h: (-h[2], h[0]))


def candidates(question, dbs=None, max_rows=100):
    """所有能接住这个问题的（库, 指标）。

    为什么要有这个：不同库里可能有同义但不同义的指标。例如「工单量」在售后库
    是 ticket_count，在订单库会因为包含「单量」而命中 order_count。这种时候
    应该把候选摆给用户选，而不是代码替他决定，也不是丢给 LLM 用默认库猜。
    """
    hits = []
    for db in (dbs or list_dbs()):
        m = try_answer(question, db, max_rows=max_rows)
        if m and m.get("sql"):
            hits.append((db, m, len(m.get("matched") or "")))
    return [{"db": db, "result": m, "matched_len": n}
            for db, m, n in rank_hits(hits)]


def try_answer(question, db, max_rows=100, semantics_dir=None, anchor_dt=None):
    """返回 {"sql", "metric", "name", ...} 或 {"skip": 原因} 或 None。

    None  = 这个库没有语义层，静默走原链路
    skip   = 有语义层但这个问题不该走指标路径（歧义/维度越界），回退 LLM
    """
    sem = load(db, semantics_dir)
    if not sem:
        return None

    # P0-3b：按 NL2S_METRICS_SOURCE 选择视图（默认 raw = 旧基线，行为不变）
    mode = metrics_source()
    if mode in ("compiled", "compiled-strict"):
        compiled = _compiled_view(db, semantics_dir)
        if compiled is not None:
            m0, _t0 = match_metric(question, compiled)
            if mode == "compiled-strict":
                if m0 is None:
                    return {"skip": "问题不在 approved 指标编译产物内"
                                    "（compiled-strict），回退 LLM"}
                sem = compiled
            elif m0 is not None:
                # 灰度双源：approved 命中走产物；但 split_metric 目标未批准时
                # 回落 raw，保证灰度期与旧基线行为逐字一致（T27 零差异的前提）。
                sp = m0.get("split_metric")
                if not sp or str(sp) in (compiled.get("_metrics") or {}):
                    sem = compiled
                # 否则保持 raw

    metric, term = match_metric(question, sem)
    if not metric:
        return {"skip": term}          # 没匹配到指标时，term 是原因

    # 语义层听不懂的时间表达，必须明确拒绝（否则会被当成"全时段"）
    bad_time = [w for w in _TIME_UNSUPPORTED if w in (question or "")]
    if bad_time:
        return {"skip": "时间表达暂不支持：%s" % "/".join(bad_time)}

    # 听不懂的计算方式，同样拒绝：不能用 SUM 冒充「平均/最高/占比」
    residue = question.replace(term, "") if term else question
    # 但指标名自身可能就含「平均」（平均客单价 / 平均订单金额 / 平均消费）：
    # 这类同义词要整体剥掉再判，否则「平均客单价是多少」会被当成「求平均值」拒掉，
    # 白白回退到 LLM——而 LLM 常常把分母写成客户数（算成 ARPU）。
    for s in (metric.get("synonyms") or []):
        if s:
            residue = residue.replace(s, "")
    bad_op = [w for w in _OP_UNSUPPORTED if w in residue]
    # 「平均客单价」里的「平均」只是修饰语：客单价本身就是比值，口径已含平均。
    # 只有比值类指标才放过，普通求和指标问「平均销售额」仍旧拒绝（不能用 SUM 冒充）。
    if bad_op and set(bad_op) <= {"平均"} and _is_ratio_metric(metric):
        bad_op = []
    if bad_op:
        return {"skip": "计算方式暂不支持：%s" % "/".join(bad_op)}

    series = detect_series(question, sem, metric)
    bad_dims = [d["key"] for d, ok in series if not ok]
    if bad_dims:
        return {"skip": "指标 %s 不支持按 %s 拆分" % (metric["key"], "/".join(bad_dims))}
    dims = [d for d, ok in series if ok]

    # 问了「各/每个/按 X」但 X 根本没配成维度：不能退化成全局汇总（那是答非所问）
    unknown_dim = detect_unknown_series(question, sem)
    if unknown_dim:
        return {"skip": "维度「%s」未在语义层配置" % unknown_dim}

    filters_raw = detect_filters(question, sem, metric)
    bad_filters = []
    for d, vals, ok in filters_raw:
        if not ok:
            bad_filters += [(d["key"], v) for v in vals]
    if bad_filters:
        return {"skip": "指标 %s 不支持按 %s 过滤" % (
            metric["key"], "/".join("%s=%s" % x for x in bad_filters))}
    filters = [(d, vals) for d, vals, ok in filters_raw if ok]

    # 用户过滤 vs 指标自身口径：交集为空就 skip，绝不拼出"执行成功但恒假"的 SQL
    conflict = _filter_conflict(filters, metric, sem)
    if conflict:
        return {"skip": conflict}

    # ---- 粒度守卫（2026-11-22）：订单级 SUM 不能按商品维度拆分
    # 实测：paid_sales 配了 brand/category 维度，SQL 变成
    #   SUM(o.paid_amount) + JOIN 明细 → 同一订单按明细行重复计数，
    # Apple 从 9097 涨到 14796（+63%），能跑、不报错、行数也对。
    # 处理：语义层若配了 split_metric（更细粒度的同源指标）就换过去，
    # 否则明确 skip 回退 LLM，绝不返回静默错数。
    split_from = None
    risky = _fanout_dims(sem, metric, dims + [d for d, _ in filters])
    if risky:
        alt = (sem.get("_metrics") or {}).get(str(metric.get("split_metric") or ""))
        if not _can_split_to(sem, metric, alt, dims, filters):
            return {"skip": "指标「%s」是订单粒度，按 %s 拆分/过滤会按明细行重复计数；"
                            "请改用商品行口径的指标" % (
                                metric.get("name") or metric.get("key"),
                                "/".join(risky))}
        c2 = _filter_conflict(filters, alt, sem)
        if c2:
            return {"skip": c2}
        split_from = metric.get("key")
        metric = alt

    # ---- 时间：先判定，再走实体守卫。否则「最近一周」会先被当成实体「一」，
    # 虽然也是 skip，但理由不对；更重要的是「6月」这类裸月份在年份推不出来时
    # 必须明确回退，不能被后面的逻辑掩盖。
    table, alias, time_col = _source(sem)
    col = metric.get("time_expr") or ("%s.%s" % (alias, time_col) if time_col else "")
    time_sql, time_label = detect_time(question, anchor_dt or anchor(db, sem),
                                       col or "t.__no_time__")
    if time_sql and not col:      # 问了时间但没配时间列：拒绝，别当全时段
        return {"skip": "语义层没有配置时间列（source.time_column）"}
    if not time_sql and time_label:
        # 句子有时间语义但解析器接不住（上季度/过去半年/最近一周/2026-Q1…）
        return {"skip": "时间表达暂不支持：%s" % time_label}

    # ---- 实体词守卫：问题里剥掉指标/维度/量词噪音后剩下的实体词，
    # 必须已被某个维度取值消费掉。否则说明用户问的是某个具体实体
    # （iPhone / 苹果手机 / MacBook），而它不是任何维度的取值——
    # 继续走快路径会返回全局总数冒充实体的数据
    # （实测：「iPhone 卖了多少件」→ 全库 21 件，看似正确的错数字）。
    residue2 = question or ""
    # 指标词/同义词/取值/维度叫法统一按大小写不敏感剥离，且**先长后短**：
    # （实测踩过两个坑：①「GMV 是多少」同义词是小写 gmv，str.replace 剥不掉
    #  大写 GMV，残留被守卫误当成实体；②先剥「客单价」会把「平均客单价」拆剩
    #  「平均」，再剥同义词就扑空，残留又误触发守卫）
    _strips = [term] + [x for x in (metric.get("synonyms") or []) if x]
    _strips += [v for _d, vals, _ok in filters_raw for v in vals]
    for d in dims:
        _strips += [s for s in (d.get("synonyms") or []) if s]
        if d.get("label"):
            _strips.append(d["label"])
    for s in sorted({x for x in _strips if x}, key=len, reverse=True):
        residue2 = re.sub(re.escape(s), "", residue2, flags=re.I)
    left = _LEFTOVER_NOISE_RX.sub("", re.sub(r"\s+", "", residue2)).lower()
    # 去掉数字和标点（2026/1 解析后残留的 "/" 不算实体；"iPhone" 的字母要留着）
    left = re.sub(r"[^a-z\u4e00-\u9fff]+", "", left)
    # 先剔除虚词/量词/时间残渣（本年度/当月/查下 之类），剩下才可能是实体词
    left_core = "".join(ch for ch in left if ch not in _BENIGN_CHARS)
    if len(left_core) >= 2 and not _covered_by_dims(left_core, sem):
        return {"skip": "问题含实体词「%s」，它不是指标 %s 的任何维度取值，回退 LLM"
                % (left_core[:12], metric["key"])}
    # 单字/残片守卫（审计 P0-3）：严格扣掉维度叫法后还剩什么，哪怕 1 个字也要拦。
    # 典型：「高优先级的工单量」= 优先级拿掉了，剩「高」= 取值 high，旧逻辑
    # 因为「优先级」是维度叫法的子串而放行 → 无过滤返回全库总数。
    rest = _unexplained_entities(left_core, sem)
    rest = "".join(ch for ch in rest if ch not in _BENIGN_CHARS)
    if rest:
        return {"skip": "问题含实体词「%s」，它不是指标 %s 的任何维度取值，回退 LLM"
                % (rest[:12], metric["key"])}

    want_limit = _detect_limit(question)
    try:
        want_limit = int(want_limit) if want_limit is not None else None
    except (TypeError, ValueError):
        want_limit = None
    limit = min(want_limit, int(max_rows)) if want_limit else None

    try:
        sql = render(sem, metric, dims, filters, time_sql, max_rows, limit=limit)
    except ValueError as e:       # 配置里的占位符/状态组拼错：skip 回退，不打 SQL
        return {"skip": "语义配置错误：%s" % e}
    return {
        "sql": sql,
        "metric": metric["key"],
        "name": metric["name"],
        "matched": term,          # 命中的同义词，跨库选择时用它比"谁更具体"
        "unit": metric.get("unit") or "",
        "base": (metric.get("base") or ("%s %s" % (table, alias))).split()[0],
        "dims": [d["key"] for d in dims],
        "filters": [{"dim": d["key"], "value": v}
                    for d, vals in filters for v in vals],
        "time": time_label,
        # 粒度切换透明化：从哪个指标换过来的（订单级 → 商品行级）
        "split_from": split_from,
        "split_note": (("「%s」是订单级口径，按商品维度拆分会重复计数，已改用「%s」"
                        "（商品行金额）") % (split_from, metric.get("name")))
                       if split_from else None,
        # 截断检测/透明化用：分组查询按 max_rows+1 探测，超过则标记 truncated
        "limit": limit,
        "limit_requested": want_limit,
        "row_limit": int(max_rows),
    }
