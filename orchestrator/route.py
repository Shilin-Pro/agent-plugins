# -*- coding: utf-8 -*-
"""规则前置路由：能用确定性规则判定的请求，不走 hop1 LLM。

为什么要这一层
--------------
hop1（决策）实测 3.7s，占单次查询 24%，但它做的事大部分是"选插件 + 填参数"，
而这两件事在多数请求里是有确定答案的：

    「每个城市的订单数」          → nl2s，参数 db/question 都已在句子里
    「给订单3001加备注：周末送」    → dml，模板和参数都能正则抽出来
    「把 D:/data/orders.xlsx 导入」→ e2s，path 和 db 都能抽出来
    「你能做什么」                → 不调插件，直接答

把这些交给 LLM，等于花 3.7 秒买一个"可能填错参数"的随机过程。
所以规则先行，**规则不确定就返回 None**，交给原来的 LLM 决策，行为与以前一致。

两阶段
------
    pick_plugin()  只决定"用哪个插件"，不看参数
    fill_params()  只决定"参数是什么"，不做二次选插件

分开的好处：观测上能区分"选错了插件"和"参数填错了"——这两类问题的修法完全不同。

保守边界（重要）
----------------
写操作只路由**句子里已经把目标状态说清楚**的情况，例如：

    「订单3001现在是已付款，帮我发货」   ← 目标 shipped + 期望 paid 都在句子里
    「给订单3001加备注：周末送」          ← 备注模板没有乐观锁，参数可完全确定

反例（不路由，交给 LLM 或追问）：

    「把订单3001发货」  ← 不知道当前状态，expect_status 填错只会 AFFECTED_MISMATCH

宁可多花 3.7 秒，也不要让规则猜一个写操作的前置状态。
"""
import re

try:
    from . import router
except ImportError:  # 允许 python orchestrator/route.py 直接跑
    import router  # type: ignore


# ---------------------------------------------------------------- 词表
# 取数意图：有"数量/聚合/排序"或"分组"信号
_QUERY_SIGNAL = re.compile(
    r"(多少|几个|几条|几笔|几单|几次|几位|数量|总数|总量|合计|总和|平均|"
    r"排名|排行|前\s*\d+|top\s*\d+|最高|最低|最多|最少|最大|最小|占比|比例|"
    r"趋势|统计|汇总|对比|每个|各个|各|按.+分|分布|明细|列表|查一下|看看)")
# 业务实体（没有实体的"多少"多半是闲聊）
_ENTITY = re.compile(
    r"(订单|客户|用户|商品|产品|货品|评价|评论|评分|退款|退货|售后|发货|物流|快递|"
    r"支付|付款|销售额|金额|收入|营收|库存|工单|分类|类目|品牌|城市|省份|渠道|"
    r"供应商|仓库|会员|优惠券)")

# 写意图（用于"排除成取数"）
_WRITE_VERB = re.compile(r"(发货|标记|改成|改为|设为|调整|修改|加备注|追加备注|退款完成|升级)")
_IMPORT_VERB = re.compile(r"(导入|入库|建表|加载|录入)")

# 「导入后有多少行 / 导入完是不是成功了」这类问句**看起来**像导入，实际是在问结果。
# 单纯用 _IMPORT_VERB 命中就路由，会把一句"查询"直接执行成写库建表——
# 用户只是问一句，表却被 DROP + 重建了。这是本文件里破坏力最大的误判。
# 判据：句子里出现"导入之后"的疑问信号（多少/几行/是否/成功没/结果…）时，
# 让给 LLM 判断（它会反问或先查），绝不走规则的写路径。
_IMPORT_RESULT_ASK = re.compile(
    r"(多少|几行|几条|几个|是否|成功|失败|完成|结果|怎么样|有没有|对吗|"
    r"导完|导入后|导入之后|导进去后)")

# 导入路径：带引号、Windows 盘符、UNC、或以表格扩展名结尾
_PATH_QUOTED = re.compile(r"[\"“”'‘’]([^\"“”'‘’]+\.(?:xlsx|xlsm|xls|csv|txt))[\"“”'‘’]", re.I)
_PATH_WIN = re.compile(r"([A-Za-z]:[\\/][^\s，。；;、]+?\.(?:xlsx|xlsm|xls|csv|txt))", re.I)
_PATH_UNC = re.compile(r"(\\\\[^\s，。；;、]+?\.(?:xlsx|xlsm|xls|csv|txt))", re.I)
_PATH_BARE = re.compile(r"([^\s，。；;、\"“”'‘’]+\.(?:xlsx|xlsm|xls|csv|txt))", re.I)
_DIR_WIN = re.compile(r"([A-Za-z]:[\\/][^\s，。；;、]*)")

# 库名：英文标识符形态；或「XX库」
_DB_TOKEN = re.compile(r"(?:数据库|库)\s*[=:：]?\s*`?([A-Za-z][A-Za-z0-9_]{2,})`?")
_DB_LIKE = re.compile(r"`([A-Za-z][A-Za-z0-9_]{2,})`")
_DB_INLINE = re.compile(r"([a-z][a-z0-9_]{2,})\s*库")

# 订单/退款/客户 ID
_ID_ORDER = re.compile(r"订单\s*[#号]?\s*(\d{3,})")
_ID_REFUND = re.compile(r"退款单?\s*[#号]?\s*(\d{3,})")
_ID_CUSTOMER = re.compile(r"客户\s*[#号]?\s*(\d{3,})")

# 状态词 -> 库里的枚举值（只映射确定等价的）
_STATUS = {
    "待付款": "pending", "未付款": "pending", "待支付": "pending",
    "已付款": "paid", "已支付": "paid",
    "已发货": "shipped",
    "已完成": "completed", "已收货": "completed",
    "已取消": "cancelled", "取消": "cancelled",
    "已关闭": "closed", "关闭": "closed",
    "已退款": "refunded",
    # 退款单的状态流（refund_finish 的 expect_status 是 approved）
    "已审核": "approved", "审核通过": "approved", "待审核": "pending",
}
_LEVEL = {"普通": "普通", "银卡": "银卡", "金卡": "金卡", "铂金": "铂金",
          "钻石": "钻石", "普通会员": "普通", "银卡会员": "银卡",
          "金卡会员": "金卡", "铂金会员": "铂金"}

# 能力询问：不调插件，直接答
_CAPABILITY = re.compile(
    r"^(你能做什么|你会什么|有什么功能|能干什么|怎么用|使用说明|帮助|help)[\?？!！。]*$", re.I)

CAPABILITY_ANSWER = (
    "我可以做三类事：\n\n"
    "1. **查数**：用自然语言问业务库，例如「每个城市的订单数」「最近 30 天的销售额」。\n"
    "2. **导入**：把 Excel/CSV 建成 MySQL 表，例如「把 D:/data/orders.xlsx 导入 excel_import」。\n"
    "3. **改单**：按固定模板发货、退款完成、加备注、调金额（需要你的角色有写权限，且会先给你确认）。\n\n"
    "直接说需求就行，不用记命令。"
)


class RuleHit(object):
    """规则命中的结果。confidence 用于观测与灰度，不参与决策阈值。"""

    __slots__ = ("plugin", "params", "rule", "confidence", "missing", "reason")

    def __init__(self, plugin, params=None, rule="", confidence=0.9,
                 missing=None, reason=""):
        self.plugin = plugin
        self.params = params or {}
        self.rule = rule
        self.confidence = confidence
        self.missing = missing or []
        self.reason = reason

    def to_decision(self):
        d = router.Decision()
        d.action = "call"
        d.plugin = self.plugin
        d.params = dict(self.params)
        d.hop = "rule"
        d.reason = "规则命中 %s（置信度 %.2f）%s" % (
            self.rule, self.confidence, ("；" + self.reason) if self.reason else "")
        return d

    def __repr__(self):
        return "<RuleHit %s %s %.2f>" % (self.plugin, self.rule, self.confidence)


# ---------------------------------------------------------------- 参数抽取
def extract_db(text, default_db=None):
    """从句子里找库名。找不到用 default_db（平台注入）。"""
    for pat in (_DB_TOKEN, _DB_INLINE, _DB_LIKE):
        m = pat.search(text or "")
        if m:
            return m.group(1)
    return default_db or ""


def extract_path(text):
    """找导入路径。返回 (path, is_dir)。目录只在明确说"目录/文件夹/整个"时才算。"""
    for pat in (_PATH_QUOTED, _PATH_WIN, _PATH_UNC, _PATH_BARE):
        m = pat.search(text or "")
        if m:
            return m.group(1), False
    if re.search(r"(目录|文件夹|整个文件夹|批量)", text or ""):
        m = _DIR_WIN.search(text or "")
        if m:
            return m.group(1), True
    return "", False


def _first_status(text):
    """句子里出现的第一个状态词（用于 expect_status）。"""
    best = None
    for word, val in _STATUS.items():
        i = (text or "").find(word)
        if i >= 0 and (best is None or i < best[0]):
            best = (i, val)
    return best[1] if best else ""


# ---------------------------------------------------------------- 阶段 1：选插件
def pick_plugin(text, manifests, default_db=None):
    """只决定用哪个插件。返回 RuleHit（params 可能为空）或 None。

    manifests: {name: manifest}，**已经按角色裁剪过**。
    所以这里不需要再判权限——没权限的插件根本不在字典里。
    """
    t = (text or "").strip()
    if not t:
        return None

    # 0. 能力询问：直接答，不调插件
    if _CAPABILITY.match(t) and "nl2s" in manifests:
        return RuleHit("__answer__", {"answer": CAPABILITY_ANSWER},
                       rule="capability", confidence=1.0)

    # 1. 导入（e2s）：动词 + 路径同时具备才路由
    #    例外：句中带"结果类疑问"时说明用户在问导入的后果，不是在让平台导入。
    #    实测「把 D:/a.csv 导入后有多少行」曾被路由成 e2s 真导入，
    #    DROP + 重建一张表只为回答一句"有多少行"。
    if "e2s" in manifests and _IMPORT_VERB.search(t) \
            and not _IMPORT_RESULT_ASK.search(t):
        path, is_dir = extract_path(t)
        if path:
            db = extract_db(t, default_db)
            if db:
                mode = "inspect" if re.search(r"(只看|查看结构|探测|不写库|预览结构)", t) else "import"
                return RuleHit("e2s", {"path": path, "db": db, "mode": mode},
                               rule="import", confidence=0.85 if is_dir else 0.95)

    # 2. 写操作（dml）：只路由"前置状态在句子里"的明确场景
    if "dml" in manifests:
        hit = _route_write(t)
        if hit:
            return hit

    # 3. 取数（nl2s）：有实体 + 有聚合/排序/分组信号，且不是写/导入意图
    if "nl2s" in manifests:
        if _WRITE_VERB.search(t) or _IMPORT_VERB.search(t):
            return None
        if _ENTITY.search(t) and _QUERY_SIGNAL.search(t):
            db = extract_db(t, default_db)
            if db:
                return RuleHit("nl2s", {"db": db, "question": t},
                               rule="query", confidence=0.9 if db != default_db else 0.8)
    return None


def _route_write(t):
    """写操作规则。全部要求"目标值 + 当前值"都能从句子里确定。"""
    # --- 加备注：模板没有乐观锁，order_id + remark 可完全确定
    m = re.search(r"订单\s*[#号]?\s*(\d{3,})\s*(?:追加|添加|加(?:个|条)?)?\s*备注\s*[:：]?\s*(.+)$", t)
    if m:
        remark = m.group(2).strip(" 。；;")
        if remark and len(remark) <= 60:
            return RuleHit("dml", {"db": "", "task": "order_remark_append",
                                   "params": {"order_id": int(m.group(1)),
                                              "remark": remark}},
                           rule="write:remark", confidence=0.95)

    # --- 发货：要求句子里给出当前状态（expect_status）
    if re.search(r"(发货|标记发货|标记为已发货)", t):
        oid = _ID_ORDER.search(t)
        cur = _first_status(t)
        if oid and cur:
            return RuleHit("dml", {"db": "", "task": "order_ship",
                                   "params": {"order_id": int(oid.group(1)),
                                              "to_status": "shipped",
                                              "expect_status": cur}},
                           rule="write:ship", confidence=0.9)

    # --- 退款完成：同样要求当前状态
    if re.search(r"(退款完成|完成退款|退款处理完|把退款.*完成)", t):
        rid = _ID_REFUND.search(t) or _ID_ORDER.search(t)
        cur = _first_status(t)
        if rid and cur:
            return RuleHit("dml", {"db": "", "task": "refund_finish",
                                   "params": {"refund_id": int(rid.group(1)),
                                              "to_status": "completed",
                                              "expect_status": cur}},
                           rule="write:refund", confidence=0.9)

    # --- 会员等级：当前等级 + 目标等级都要有
    m = re.search(r"客户\s*[#号]?\s*(\d{3,}).{0,12}?(?:当前|现在|目前)?\s*(?:是|为)\s*"
                  r"(普通会员|银卡会员|金卡会员|铂金会员|普通|银卡|金卡|铂金).{0,12}?"
                  r"(?:改成|改为|设为|升级到?|调整到?)\s*"
                  r"(普通会员|银卡会员|金卡会员|铂金会员|普通|银卡|金卡|铂金)", t)
    if m:
        return RuleHit("dml", {"db": "", "task": "customer_level_set",
                               "params": {"customer_id": int(m.group(1)),
                                          "expect_level": _LEVEL[m.group(2)],
                                          "to_level": _LEVEL[m.group(3)]}},
                       rule="write:level", confidence=0.9)
    return None


# ---------------------------------------------------------------- 阶段 2：填参数
def fill_params(plugin, text, manifest, hit=None, default_db=None):
    """只填参数，不重新选插件。

    规则已经填过的直接返回；没填的字段按插件补（db 优先 default_db）。
    返回 (params, missing_keys)。missing 非空表示规则填不全，交给 LLM。
    """
    params = dict((hit.params if hit else {}) or {})
    spec = (manifest or {}).get("params") or {}
    t = text or ""

    if plugin == "nl2s":
        # 问句里显式带的库名（「excel_import 库里…」）只是定位上下文：
        # db 参数已经单独传了，**不要**再把它留在 question 里——指标匹配器
        # 会把英文库名当成"说不清的实体"而拒绝，于是静默落到 LLM 路径
        # （2026-11-21 QA D5 同源缺陷）。
        q = t
        db_hint = params.get("db") or extract_db(t, default_db)
        if db_hint:
            cleaned = re.sub(r"%s\s*(?:数据库|库)[里内中]?\s*"
                             % re.escape(db_hint), "", q).strip()
            if cleaned:
                q = cleaned
        params["question"] = q
        params.setdefault("max_rows", 100)
    params["db"] = params.get("db") or extract_db(t, default_db)
    if plugin == "e2s":
        if not params.get("path"):
            path, _is_dir = extract_path(t)
            if path:
                params["path"] = path
        params.setdefault("mode", "import")
    if plugin == "dml" and not params.get("params"):
        w = _route_write(t)
        if w and w.plugin == "dml":
            params.update(w.params)

    missing = [k for k, v in spec.items()
               if isinstance(v, dict) and v.get("required")
               and (params.get(k) in (None, ""))]
    return params, missing


# ---------------------------------------------------------------- 省略式问句
# 有「轻量会话背景」时，只有省略式问句才必须让给 LLM 补全；完整问句仍走规则，
# 否则第一轮之后所有问题都要多花 1~2 秒（2026-11-21 UX 实测）。
_ELLIPSIS_HEAD = re.compile(
    r"^(那|这|它|其|再|还|另外|然后|接着|按|依|各|每|只|去|去掉|加上|换成|换|"
    r"排序|升序|降序|给我|帮我|看下|查下|查查|看看|呢|也|都|前\s*\d|top\s*\d|前几)")


def looks_elliptical(text):
    """判断问题是否"省略式"（脱离上一轮就语义不完整）。

    保守判定：短句（<=12 字）或以「按/再/那/各/去掉…」开头。
    只用于"有背景时要不要把规则路由让给 LLM"，不参与缓存/快路径。
    """
    t = (text or "").strip()
    if not t:
        return False
    if len(t) <= 12:
        return True
    return bool(_ELLIPSIS_HEAD.match(t))


# ---------------------------------------------------------------- 多意图
_SPLIT = re.compile(r"(然后|接着|再帮我|再帮我把|顺便|并且|之后|；|;)")
_ACTION = re.compile(r"(查|看|统计|算|导入|入库|发货|退款|改|调整|加备注|删除|导出)")


def split_intents(text):
    """把一句话拆成多个动作。拆不准就返回 []（调用方按单意图处理）。

    只在"连接词两侧都有独立动作"时才拆：
        「查一下每个城市的订单数，然后把订单3001标记发货」 -> 2 段
        「查一下然后告诉我」                              -> []（第二段不是动作）
    """
    t = (text or "").strip()
    if not t or not _SPLIT.search(t):
        return []
    parts = [p.strip(" ，,。") for p in _SPLIT.split(t) if p and not _SPLIT.fullmatch(p)]
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return []
    for p in parts:
        if not _ACTION.search(p) or len(p) < 4:
            return []
    return parts


def decide(text, manifests, default_db=None):
    """规则决策入口：命中返回 Decision，未命中返回 None（调用方走 LLM）。"""
    hit = pick_plugin(text, manifests, default_db=default_db)
    if not hit:
        return None
    if hit.plugin == "__answer__":
        d = router.Decision()
        d.action = "answer"
        d.answer = hit.params.get("answer", "")
        d.hop = "rule"
        d.reason = "规则命中 %s" % hit.rule
        return d
    params, missing = fill_params(hit.plugin, text, manifests.get(hit.plugin), hit,
                                  default_db=default_db)
    if missing:
        return None          # 参数不全就不硬来，交给 LLM
    hit.params = params
    d = hit.to_decision()
    d.params = params
    return d
