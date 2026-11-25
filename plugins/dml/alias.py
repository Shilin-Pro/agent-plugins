# -*- coding: utf-8 -*-
"""别名解析：把主 LLM 说的中文/近似词映射到模板名和参数名。

为什么需要：主 LLM 只看到 manifest 摘要，不知道具体模板名（order_ship）
和参数名（order_id / expect_status），实测会填成「发货」「订单号」「当前状态」。

这层是**防御性**的：即使提示词没到位，写操作也不能因为叫错名字就乱执行。
解析不出来的，宁可报错也不猜。
"""

# 模板名别名
TASK_ALIASES = {
    "发货": "order_ship", "标记发货": "order_ship", "已发货": "order_ship",
    "ship": "order_ship", "shipment": "order_ship",
    "退款": "refund_finish", "退款完成": "refund_finish", "处理退款": "refund_finish",
    "refund": "refund_finish",
    "改金额": "order_amount_adjust", "调整金额": "order_amount_adjust",
    "改优惠": "order_amount_adjust", "补差价": "order_amount_adjust",
    "调整": "order_amount_adjust", "amount": "order_amount_adjust",
    "备注": "order_remark_append", "加备注": "order_remark_append",
    "追加备注": "order_remark_append", "remark": "order_remark_append",
    "改等级": "customer_level_set", "会员等级": "customer_level_set",
    "升级": "customer_level_set", "等级": "customer_level_set",
    "level": "customer_level_set",
    # 库存绝对赋值（2026-11-23）。注意：这里只放"设为/改成"这类绝对语义，
    # 「补货」「加库存」仍归 product_restock（增量），两者语义不能混。
    "改库存": "product_stock_set", "库存改为": "product_stock_set",
    "库存改成": "product_stock_set", "库存设为": "product_stock_set",
    "设置库存": "product_stock_set", "库存设置为": "product_stock_set",
    "stock_set": "product_stock_set",
}

# 参数名别名（跨模板通用）
PARAM_ALIASES = {
    "订单号": "order_id", "订单id": "order_id", "订单编号": "order_id",
    "order_no": "order_id", "orderid": "order_id", "id": "order_id",
    "退款单号": "refund_id", "退款id": "refund_id", "refundid": "refund_id",
    "客户号": "customer_id", "客户id": "customer_id", "用户id": "customer_id",
    "当前状态": "expect_status", "原状态": "expect_status", "现状": "expect_status",
    "expect": "expect_status", "status": "expect_status",
    "目标状态": "to_status", "新状态": "to_status", "改为": "to_status",
    "当前等级": "expect_level", "原等级": "expect_level",
    "目标等级": "to_level", "新等级": "to_level",
    "当前优惠": "expect_discount", "原优惠": "expect_discount",
    "变动额": "delta_amount", "金额": "delta_amount", "差额": "delta_amount",
    "内容": "remark", "备注内容": "remark", "文本": "remark",
    "商品名": "product_name", "商品名称": "product_name",
    "productname": "product_name", "名称": "product_name",
    "库存": "stock_qty", "库存数": "stock_qty", "库存数量": "stock_qty",
    "stock": "stock_qty", "qty": "stock_qty",
}


def normalize_task(task, known):
    """把 task 归一化到注册表里的模板名。返回 (name, err)。"""
    if not task:
        return None, "缺少 task"
    t = str(task).strip()
    if t in known:
        return t, None
    low = t.lower().replace("-", "_").replace(" ", "_")
    if low in known:
        return low, None
    # 精确别名
    if t in TASK_ALIASES and TASK_ALIASES[t] in known:
        return TASK_ALIASES[t], None
    # 包含匹配（如「帮我发货」）
    hits = [(len(k), v) for k, v in TASK_ALIASES.items() if k in t and v in known]
    if hits:
        # 最长别名优先：「处理退款」要赢过「退款」，「调整金额」要赢过「调整」。
        # 同长度命中多个**不同**模板时必须是歧义，不能按字母序挑一个——
        # 「调整订单备注」会同时命中「调整→金额」和「备注→备注」，
        # sorted()[0] 会选中"改钱"的模板（审计 P2 #21）。
        best = max(h[0] for h in hits)
        cands = sorted({v for ln, v in hits if ln == best})
        if len(cands) > 1:
            return None, ("任务有歧义：「%s」可能对应 %s，请说明要改的是哪一个"
                          % (t, "、".join(cands)))
        return cands[0], None
    # 模板名本身出现在里面
    for k in known:
        if k in low:
            return k, None
    return None, "未知模板: %s" % t


def normalize_params(task, params, spec):
    """把参数名归一化到模板声明的名字。未声明的直接丢弃（不猜）。

    对 const 参数（模板锁定的值，如 to_status="shipped"）：
    始终以模板为准。LLM 填「已发货」也不会变成 SQL 里的值，
    因为它根本不是 SQL 参数——SQL 里写的是 :to_status，值由模板给。
    这里覆盖并记录下来，不是静默篡改。
    """
    spec_params = (spec.get("params") or {})
    out = {}
    dropped = []
    overridden = {}
    fuzzy = []
    for k, v in (params or {}).items():
        key = str(k).strip()
        if key in spec_params:
            out[key] = v
            continue
        alias = PARAM_ALIASES.get(key) or PARAM_ALIASES.get(key.lower())
        if alias and alias in spec_params:
            out[alias] = v
            continue
        # 拼写近似：LLM 会漏字母（实测把 remark 写成 rema）
        near = _nearest(key, spec_params)
        if near:
            out[near] = v
            fuzzy.append({"given": key, "used": near})
            continue
        dropped.append(k)

    # 也检查同义词表里的近似拼写（rema -> remark 不在 PARAM_ALIASES 里）
    for name, d in spec_params.items():
        d = d or {}
        if name in out or not d.get("required"):
            continue
        for k in list((params or {}).keys()):
            if str(k) not in spec_params and _similar(str(k), name):
                out[name] = params[k]
                fuzzy.append({"given": str(k), "used": name})
                break

    # const 参数强制以模板为准
    for name, d in spec_params.items():
        d = d or {}
        c = d.get("const")
        if c is None:
            continue
        if name in out and out[name] != c:
            overridden[name] = {"given": out[name], "used": c}
        out[name] = c
    # 缺必填时：先试同义词，再用模板 const 自动填
    for name, d in spec_params.items():
        d = d or {}
        if name in out or not d.get("required"):
            continue
        for alias_k, alias_v in PARAM_ALIASES.items():
            if alias_v == name and alias_k in (params or {}):
                out[name] = params[alias_k]
                break
        # 模板锁定的值（const）不该要求 LLM 提供，自动补上
        if name not in out and d.get("const") is not None:
            out[name] = d["const"]
    return out, dropped, overridden, fuzzy


def _similar(a, b):
    """两个标识符是否像同一个词的拼写变体（漏字母/多字母/顺序微调）。"""
    a, b = a.lower(), b.lower()
    if a == b:
        return True
    if len(a) < 3 or len(b) < 3:
        return False
    la, lb = len(a), len(b)
    if abs(la - lb) > 3:
        return False
    # 一个是否是另一个的前缀/子序列（漏字母）
    if la < lb and b.startswith(a):
        return True
    if la > lb and a.startswith(b):
        return True
    # 编辑距离 <= 2
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i]
        for j in range(1, lb + 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (a[i - 1] != b[j - 1])))
        prev = cur
    return prev[lb] <= 2


def _nearest(key, spec_params):
    """在模板声明的参数里找拼写最接近的。"""
    for name in spec_params:
        if _similar(str(key), name):
            return name
    return None