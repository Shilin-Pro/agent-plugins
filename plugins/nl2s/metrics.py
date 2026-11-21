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

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.dirname(os.path.dirname(_HERE))       # agent-plugins/
DEFAULT_DIR = os.environ.get("SEMANTICS_DIR") or os.path.join(
    _AGENT_ROOT, "data", "semantics")

_CACHE = {}
_ANCHOR = {}

_SERIES_MARKERS = ("每个", "各", "按", "分", "分别", "不同", "哪些", "排名", "排行",
                   "top", "前几", "前 5", "前5")
_CJK = re.compile(r"[\u4e00-\u9fff]+")

# 语义层目前不支持的时间表达。**必须显式拒绝**，不能当没看见——
# 否则「上季度销售额」会被当成全时段总额返回，用户看到一个像对的错数字。
_TIME_UNSUPPORTED = ("季度", "本周", "这周", "上周", "月初", "月底", "年初", "年底",
                     "近三个月", "近半年", "近一年", "同比", "环比", "上年同期",
                     "今天", "昨天", "前天", "本日", "当日")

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


def _resolve_filter(f, sem):
    """把 {status:paid} 展开成 ('completed','shipped','refunded')。"""
    def rep(m):
        vals = (sem.get("status_groups") or {}).get(m.group(1))
        if not vals:
            raise KeyError("未定义的状态组：%s" % m.group(1))
        return "(" + ", ".join("'%s'" % str(v).replace("'", "''") for v in vals) + ")"
    return re.sub(r"\{status:([a-z_]+)\}", rep, f)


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
    """问题里出现的具体取值 -> WHERE。返回 [(dim, value, allowed)]。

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
    return kept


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


def detect_time(question, anchor_dt=None, column="o.order_time"):
    """返回 (SQL 片段, 人话标签) 或 (None, None)。基准是数据截止日，不是今天。"""
    a = anchor_dt or datetime.datetime.now()
    q = question or ""
    m = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", q)
    if m:
        s, e = _month_range(int(m.group(1)), int(m.group(2)))
        return ("%s >= '%s' AND %s < '%s'" % (column, s, column, e)), "%s年%s月" % (m.group(1), m.group(2))
    if re.search(r"本月|这个月", q):
        s, e = _month_range(a.year, a.month)
        return ("%s >= '%s' AND %s < '%s'" % (column, s, column, e)), "本月"
    if re.search(r"上月|上个月", q):
        y, mo = (a.year, a.month - 1) if a.month > 1 else (a.year - 1, 12)
        s, e = _month_range(y, mo)
        return ("%s >= '%s' AND %s < '%s'" % (column, s, column, e)), "上月"
    m = re.search(r"(?:最近|近)\s*(\d{1,2})\s*天", q)
    if m:
        n = max(1, int(m.group(1)))
        start = (a - datetime.timedelta(days=n - 1)).date().isoformat()
        end = (a + datetime.timedelta(days=1)).date().isoformat()
        return ("%s >= '%s' AND %s < '%s'" % (column, start, column, end)), "最近%s天" % n
    if re.search(r"今年", q):
        s, e = _month_range(a.year, 1)[0], _month_range(a.year, 12)[1]
        return ("%s >= '%s' AND %s < '%s'" % (column, s, column, e)), "今年"
    if re.search(r"去年", q):
        s, e = _month_range(a.year - 1, 1)[0], _month_range(a.year - 1, 12)[1]
        return ("%s >= '%s' AND %s < '%s'" % (column, s, column, e)), "去年"
    m = re.search(r"(\d{1,2})\s*月", q)
    if m:
        mo = int(m.group(1))
        if 1 <= mo <= 12:
            y = a.year if mo <= a.month else a.year - 1
            s, e = _month_range(y, mo)
            return ("%s >= '%s' AND %s < '%s'" % (column, s, column, e)), "%s月" % mo
    return None, None


# ---------------------------------------------------------------- 渲染
def render(sem, metric, dims, filters, time_sql, max_rows=100, limit=None):
    """按配置拼 SQL。值全部来自白名单，仍然做一次转义。"""
    needed, seen = [], set()
    for k in (metric.get("use") or []):
        if k not in seen:
            seen.add(k); needed.append(k)
    for d in dims:
        for k in (d.get("use") or []):
            if k not in seen:
                seen.add(k); needed.append(k)
    # 过滤用的维度同样需要 JOIN，否则 WHERE p.brand=... 会报 1054
    for d, _v in filters:
        for k in (d.get("use") or []):
            if k not in seen:
                seen.add(k); needed.append(k)
    joins = [sem["joins"][k] for k in sem.get("join_order") or [] if k in seen]

    where = [_resolve_filter(f, sem) for f in (metric.get("filters") or [])]
    for d, v in filters:
        where.append("%s = '%s'" % (d["expr"], str(v).replace("'", "''")))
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
def _detect_limit(question, max_rows):
    """「前 5 个 / top10」-> LIMIT。没有就返回 None。"""
    m = re.search(r"(?:前|top)\s*(\d{1,3})", question or "", re.I)
    if not m:
        return None
    return max(1, min(int(m.group(1)), int(max_rows)))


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

    metric, term = match_metric(question, sem)
    if not metric:
        return {"skip": term}          # 没匹配到指标时，term 是原因

    # 语义层听不懂的时间表达，必须明确拒绝（否则会被当成"全时段"）
    bad_time = [w for w in _TIME_UNSUPPORTED if w in question]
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
    bad_filters = [(d["key"], v) for d, v, ok in filters_raw if not ok]
    if bad_filters:
        return {"skip": "指标 %s 不支持按 %s 过滤" % (
            metric["key"], "/".join("%s=%s" % x for x in bad_filters))}
    filters = [(d, v) for d, v, ok in filters_raw if ok]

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
    _strips += [v for _d, v, _ok in filters_raw if v]
    for d in dims:
        _strips += [s for s in (d.get("synonyms") or []) if s]
        if d.get("label"):
            _strips.append(d["label"])
    for s in sorted({x for x in _strips if x}, key=len, reverse=True):
        residue2 = re.sub(re.escape(s), "", residue2, flags=re.I)
    left = _LEFTOVER_NOISE_RX.sub("", re.sub(r"\s+", "", residue2)).lower()
    left = re.sub(r"[\d.\-]+", "", left)
    if len(left) >= 2 and not _covered_by_dims(left, sem):
        return {"skip": "问题含实体词「%s」，它不是指标 %s 的任何维度取值，回退 LLM"
                % (left[:12], metric["key"])}

    table, alias, time_col = _source(sem)
    col = metric.get("time_expr") or ("%s.%s" % (alias, time_col) if time_col else "")
    time_sql, time_label = detect_time(question, anchor_dt or anchor(db, sem),
                                       col or "t.__no_time__")
    if time_sql and not col:      # 问了时间但没配时间列：拒绝，别当全时段
        return {"skip": "语义层没有配置时间列（source.time_column）"}

    sql = render(sem, metric, dims, filters, time_sql, max_rows,
                 limit=_detect_limit(question, max_rows))
    return {
        "sql": sql,
        "metric": metric["key"],
        "name": metric["name"],
        "matched": term,          # 命中的同义词，跨库选择时用它比"谁更具体"
        "unit": metric.get("unit") or "",
        "base": (metric.get("base") or ("%s %s" % (table, alias))).split()[0],
        "dims": [d["key"] for d in dims],
        "filters": [{"dim": d["key"], "value": v} for d, v in filters],
        "time": time_label,
    }
