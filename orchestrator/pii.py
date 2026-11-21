# -*- coding: utf-8 -*-
"""结果脱敏：把 PII 从"要给模型看的数据"里摘掉。

为什么必须做（审计 P1 #6）
--------------------------
e2s 在"写 catalog 的样本行"上调过 `core.mask_pii`，但**查询侧没有**：
一次 nl2s 查询的最多 50 行原始数据（姓名/手机号/地址）会原样进云端 LLM 的
prompt。银行/金融场景这是一票否决项。

为什么按列名判断而不是猜内容：
猜内容会误伤（`product_name` 不是 PII），而按列名判断漏了也只是"少脱一层"，
再加规则即可。这条和 core.mask_pii 的取舍一致。

放在 orchestrator 而不是 platform_app：
数据要出内网发生在"拼 prompt"这一步，组装 prompt 的代码在 orchestrator。
platform_app 已经把 analysis 移到这一层，依赖方向才是正的。
"""
import re

MASK = "***"

# 列名 -> PII 类型。只收"确定是个人信息"的命名，宁可少认，不要误伤业务字段。
_RULES = (
    ("phone", re.compile(
        r"(phone|mobile|^tel$|_tel$|telephone|contact_?no|手机|电话|联系方式)", re.I)),
    ("idcard", re.compile(
        r"(id_?card|id_?no|identity|身份证|证件号|护照)", re.I)),
    ("email", re.compile(r"(e-?mail|邮箱)", re.I)),
    ("address", re.compile(
        r"(address|addr|收货地址|详细地址|家庭住址|^地址$|_地址)", re.I)),
    ("bank", re.compile(
        r"(bank_?card|card_?no|account_?no|银行卡|卡号|开户行|银行账号)", re.I)),
    ("secret", re.compile(r"(password|passwd|secret|token|密码|口令)", re.I)),
    ("name", re.compile(
        r"(customer_?name|user_?name|real_?name|contact_?name|receiver|consignee"
        r"|客户姓名|客户名|用户名|联系人|收件人|收货人|真实姓名)", re.I)),
)

# 明确不是 PII 的列（防止上面 name 类规则误伤）
_NOT_PII = re.compile(
    r"(product|goods|item|brand|category|table|file|metric|task|plugin|"
    r"商品名|品牌|类目|分类名)", re.I)


def kind_of(column):
    """列名 -> PII 类型 or None。"""
    name = str(column or "")
    if not name:
        return None
    if _NOT_PII.search(name):
        return None
    for kind, rx in _RULES:
        if rx.search(name):
            return kind
    return None


def _mask_value(kind, v):
    if v is None or v == "":
        return v
    s = str(v)
    if kind == "phone":
        # 保留前 3 后 2，够模型看出"这是个手机号"，又拼不出完整号码
        return (s[:3] + "****" + s[-2:]) if len(s) >= 7 else MASK
    if kind == "email":
        at = s.find("@")
        if at > 0:
            return s[0] + "***" + s[at:]
        return MASK
    if kind == "idcard" and len(s) >= 10:
        return s[:4] + "**********" + s[-2:]
    return MASK


def mask_row(row):
    """脱敏一行（dict）。非 dict 原样返回。"""
    if not isinstance(row, dict):
        return row
    out = {}
    for k, v in row.items():
        kind = kind_of(k)
        out[k] = _mask_value(kind, v) if kind else v
    return out


def mask_rows(rows):
    """脱敏 list[dict]。非 list 原样返回，绝不抛。"""
    if not isinstance(rows, list):
        return rows
    return [mask_row(r) if isinstance(r, dict) else r for r in rows]


def mask_payload(obj, keys=("rows", "records", "result", "data")):
    """在字典里就地脱敏常见的结果集键。返回新 dict。"""
    if not isinstance(obj, dict):
        return obj
    out = dict(obj)
    for k in keys:
        v = out.get(k)
        if isinstance(v, list):
            out[k] = mask_rows(v)
    return out
