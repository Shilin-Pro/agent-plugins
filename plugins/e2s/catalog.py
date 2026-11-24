# -*- coding: utf-8 -*-
"""catalog 生成器：MySQL 里已建好的表 → data/catalog/<db>/_index.json + 每表 .md。

绝对原则（契约第 7 节 + 任务书）：
  表名 / 字段名 / 类型 / 行数 / 取值 —— 全部由程序从库里查，LLM 一个字都不许改。
  中文说明（zh_desc / 字段说明 / keywords）可以由云端 LLM 生成，但 LLM 返回的
  表名、字段名必须能在真实结构里命中，否则整条丢弃。
  这跟 core.apply_database_inference 的策略一致：LLM 只负责「理解」，
  不负责「事实」。

为什么不用 core.collect_schema：
  它每列跑 3 条 SQL（COUNT DISTINCT + 2 次 DISTINCT LIMIT），
  30 张表 × 20 列 ≈ 1800 次往返，本机也要几十秒。
  catalog 只要「行数 + 每列少量样例 + 小基数列的全部值」，
  用 1 条 information_schema 查询拿列定义、1 条 UNION ALL 拿全部行数，
  再只对小基数列取枚举，快一到两个数量级。

注：README 与代码里用 BT 变量表示反引号（chr(96)），不直接写字面量。
"""
import json
import os
import re
from datetime import date, datetime

BT = chr(96)           # MySQL 标识符引号，避免源码里出现字面反引号

# 取值列 / 枚举列的裁剪参数（和 core.build_schema_prompt 同一口径：
# 单值 ≤24 字符、总长 ≤60 字符，避免长单号占满 catalog）
EACH_CAP = 24
TOTAL_CAP = 60
ENUM_CAP = 12          # 唯一值 ≤ 12 的列当作枚举列，列出全部值
MAX_KEYWORDS = 20
MAX_ZH_DESC = 32
# catalog 中文说明的 LLM 超时（秒）。超时/失败自动退回规则，不影响入库。
# 实测：10 张表 95 个字段的一次描述调用约 50s（云端 DeepSeek V4.1 Flash（deepseek-flash）），
# 所以超时给 120s；但 catalog 是「数据进库之后」才做的可降级步骤，
# 超时只退回规则词典，不影响导入本身。
DESC_LLM_TIMEOUT = 120

# 这些列名的「全部值」对写 SQL 没帮助，不列枚举
SKIP_ENUM_HINTS = ("no", "code", "sn", "uuid", "url", "link", "time", "date",
                   "at", "id", "email", "content", "remark")
# 2026-11-24 修：以前用 `hint in 列名` 的子串判断，短词会大面积误伤——
# "status" 含 "at"、"paid" 含 "id"，于是**所有状态列都没被当成枚举**，
# catalog 的「取值」只剩 2 个样例，看起来就像"枚举漂移"。
# 现在按**词元**匹配：order_no / sku_code / changed_at 仍然跳过，status 不再误伤。
_SKIP_ENUM_TOKENS = frozenset(SKIP_ENUM_HINTS)


def _skip_enum_col(name):
    toks = [t for t in re.split(r"[^a-z0-9]+", str(name).lower()) if t]
    return any(t in _SKIP_ENUM_TOKENS for t in toks)

# core.detect_relations 认为 fact/dim/log 这类词不表示业务实体
_STOP_TOKENS = {"fact", "dim", "tbl", "table", "data", "info", "log", "sys",
                "tmp", "v2"}

# 表名/字段名 → 中文（规则兜底用；LLM 可用时优先用 LLM 的）
TOKEN_ZH = {
    "category": "分类", "customer": "客户", "user": "用户", "member": "会员",
    "product": "商品", "goods": "商品", "item": "明细", "order": "订单",
    "payment": "支付", "pay": "支付", "shipment": "发货", "ship": "发货",
    "express": "快递", "refund": "退款", "return": "退货", "review": "评价",
    "rate": "评分", "status": "状态", "log": "日志", "record": "记录",
    "coupon": "优惠券", "channel": "渠道", "stock": "库存", "inventory": "库存",
    "warehouse": "仓库", "supplier": "供应商", "employee": "员工",
    "staff": "员工", "department": "部门", "sales": "销售", "sale": "销售",
    "revenue": "营收", "invoice": "发票", "account": "账户", "bill": "账单",
    "transaction": "交易", "visit": "访问", "click": "点击", "campaign": "活动",
}


# --------------------------------------------------------------------------
# 1. 从库里读真实结构（唯一的「事实来源」）
# --------------------------------------------------------------------------
def _qi(name):
    """反引号包裹标识符并转义。"""
    s = str(name).replace(BT, BT + BT)
    return BT + s + BT


def _row_counts(conn, db, tables):
    """一条 UNION ALL 拿全部表的精确行数（比 information_schema.TABLES 准）。"""
    parts = ["SELECT %d AS idx, COUNT(*) AS n FROM %s.%s"
             % (i, _qi(db), _qi(t)) for i, t in enumerate(tables)]
    sql = " UNION ALL ".join(parts)
    out = {}
    try:
        for row in conn.exec_driver_sql(sql):
            out[tables[int(row[0])]] = int(row[1])
        return out
    except Exception:
        for t in tables:
            try:
                out[t] = int(conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM %s.%s" % (_qi(db), _qi(t))).scalar() or 0)
            except Exception:
                out[t] = 0
        return out


def _column_defs(conn, db):
    """一条 information_schema 查询拿全部表的列定义（保持原始列顺序）。"""
    sql = ("SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE "
           "FROM information_schema.COLUMNS "
           "WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME, ORDINAL_POSITION")
    rows = conn.exec_driver_sql(sql, (db,)).fetchall()
    out = {}
    for tname, cname, ctype, nullable in rows:
        tname, cname = str(tname), str(cname)
        if cname.startswith("_"):        # _id / _imported_at 是 e2s 内部列
            continue
        out.setdefault(tname, []).append({
            "name": cname,
            "dtype": _tidy_type(ctype),
            "nullable": (str(nullable).upper() == "YES"),
        })
    return out


def _tidy_type(t):
    """类型字符串规整：去 COLLATE 噪声、INTEGER→INT、统一大写。

    information_schema 返回的是小写 int / varchar(32)，
    而契约第 7 节和已有 catalog 种子文件用的是 INT / VARCHAR(32)。
    catalog 是给 nl2s 和主模型读的，格式必须一致，所以在这里统一大写。
    """
    s = re.sub(r"\s+COLLATE\s+\S+", "", str(t), flags=re.I)
    s = s.replace("INTEGER", "INT").strip()
    return s.upper()


def _table_names(conn, db):
    sql = ("SELECT TABLE_NAME FROM information_schema.TABLES "
           "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' "
           "ORDER BY TABLE_NAME")
    return [str(r[0]) for r in conn.exec_driver_sql(sql, (db,)).fetchall()]


def _col_values(conn, db, table, col, cap):
    """取一列的非空去重值（最多 cap 个），返回 (values, n_distinct_or_0)。

    只查一次；返回个数 < cap 说明它是「基数列」，个数即精确唯一值数；
    达到 cap 说明基数大，精确数不再单独查（对 catalog 没用）。
    """
    sql = ("SELECT DISTINCT %s FROM %s.%s WHERE %s IS NOT NULL LIMIT %d"
           % (_qi(col), _qi(db), _qi(table), _qi(col), cap + 1))
    vals = []
    try:
        for row in conn.exec_driver_sql(sql):
            v = row[0]
            if v is None:
                continue
            # date 型不能带 00:00:00 —— catalog 的「取值」列要能一眼看出形态
            if isinstance(v, datetime):
                s = v.strftime("%Y-%m-%d %H:%M:%S")
            elif isinstance(v, date):
                s = v.strftime("%Y-%m-%d")
            else:
                s = str(v)
            s = s.strip()
            if s:
                vals.append(s)
    except Exception:
        return [], 0
    if len(vals) <= cap:
        return vals, len(vals)
    return vals[:cap], 0


def _count_distinct(conn, db, table, col):
    try:
        sql = ("SELECT COUNT(DISTINCT %s) FROM %s.%s WHERE %s IS NOT NULL"
               % (_qi(col), _qi(db), _qi(table), _qi(col)))
        return int(conn.exec_driver_sql(sql).scalar() or 0)
    except Exception:
        return 0


def collect(engine, db, enum_cap=ENUM_CAP, sample_n=3):
    """从 MySQL 读 catalog 需要的全部事实。

    返回 {表名: {"rows": int, "cols": [{name,dtype,nullable,n_distinct,samples,enum}]}}
    只读，不写库。
    """
    with engine.connect() as conn:
        tables = _table_names(conn, db)
        if not tables:
            return {}
        rows = _row_counts(conn, db, tables)
        defs = _column_defs(conn, db)

        schema = {}
        for tname in tables:
            cols = []
            for c in defs.get(tname, []):
                low = c["name"].lower()
                vals, ndist = _col_values(conn, db, tname, c["name"], enum_cap)
                is_idish = (low == "id" or low.endswith("_id")
                            or low.endswith("_no") or low.endswith("_code"))
                if is_idish and not ndist:
                    ndist = _count_distinct(conn, db, tname, c["name"])
                enum = []
                if 2 <= ndist <= enum_cap and not _skip_enum_col(low):
                    enum = vals
                cols.append({
                    "name": c["name"],
                    "dtype": c["dtype"],
                    "nullable": c["nullable"],
                    "n_distinct": ndist,
                    "samples": vals[:sample_n],
                    "enum": enum,
                })
            schema[tname] = {"rows": int(rows.get(tname, 0)), "cols": cols}
    return schema


# --------------------------------------------------------------------------
# 2. 主键 / 外键（程序检测，不用 LLM）
# --------------------------------------------------------------------------
def _tokens(name):
    """表名/字段名 → 业务实体 token 集合（去掉 01_ 前缀、fact/dim/log 等结构词）。"""
    t = str(name).lower()
    t = re.sub(r"^\d+_", "", t)
    t = re.sub(r"^(ecom|demo|test|mydb|e2s)_", "", t)
    out = set()
    for p in re.split(r"[_\-\s]+", t):
        if not p or p.isdigit() or p in _STOP_TOKENS:
            continue
        out.add(p)
        if p.endswith("s") and len(p) > 3:
            out.add(p[:-1])
    return out


def _entity_of(col):
    low = str(col).lower()
    if low.endswith("_id"):
        return _tokens(low[:-3])
    return set()


def detect_relations(schema, core):
    """外键关系：复用 core.detect_relations（只看名字 + 唯一性，不猜）。"""
    payload = {}
    for tname, info in schema.items():
        cols = []
        for c in info["cols"]:
            d = dict(c)
            d["_table_rows"] = info["rows"]
            cols.append(d)
        payload[tname] = cols
    try:
        return core.detect_relations(payload)
    except Exception:
        return []


def detect_pk(table, info):
    """主键：唯一性=1 且列名实体能对上表名的 *_id。"""
    rows = info["rows"]
    if rows <= 0:
        return ""
    ttok = _tokens(table)
    best, best_score = "", -1
    for c in info["cols"]:
        if not c["name"].lower().endswith("_id") or c["n_distinct"] != rows:
            continue
        etok = _entity_of(c["name"])
        if not etok or not etok.issubset(ttok):
            continue
        score = len(etok) * 10 + (5 if etok == ttok else 0)
        if score > best_score:
            best, best_score = c["name"], score
    return best


# --------------------------------------------------------------------------
# 3. 中文说明：LLM 生成（可失败），规则兜底
# --------------------------------------------------------------------------
_DESC_SYSTEM = """你是数据库目录（catalog）的元数据编辑。输入是一个 MySQL 库的真实表结构，
请为每张表生成「给中文用户找表用」的摘要，并为每个字段写一句中文说明。

## 只输出 JSON，不要任何解释、不要 markdown 代码块

{
  "tables": {
    "表名（必须与输入完全一致）": {
      "zh_desc": "6~20 个字的表用途，用斜杠分隔同义词，例如 客户/用户/会员",
      "keywords": ["中文检索词", "english_token"],
      "columns": {
        "字段名（必须与输入完全一致）": "中文说明，10 字以内"
      }
    }
  }
}

## 硬性规则

1. 表名、字段名必须逐字照抄输入，一个都不许编造、不许改大小写。
2. zh_desc 要写成「用户在提问里真的会打的词」，
   例如 02_dim_customer → 客户/用户/会员，04_fact_order → 订单/成交。
   不要写「这张表记录了……」这种解释句。
3. keywords 是给关键词检索用的，要覆盖：
   - 中文同义词（订单/成交/下单、评价/评论/评分）
   - 该表字段的业务含义（城市、省份、金额、状态……）
   - 表名和字段名的英文 token
   每张表 8~20 个，不要放纯数字，不要放「表」「数据」这种空词。
4. 字段说明按字段名和样例值判断，写短语不写句子（客户 ID、优惠金额、会员等级）。
5. 只有输入里给了 all_values 的字段才是枚举字段；不要给别的字段编造取值。
6. 金额类字段说明里带上「金额」，时间类带上「时间/日期」，0/1 布尔字段写「是否 X（0/1）」。"""


def _llm_payload(schema, max_samples=3):
    """喂给 LLM 的紧凑结构：只给真实列名/类型/样例/枚举值。"""
    tables = []
    for tname, info in schema.items():
        cols = []
        for c in info["cols"]:
            item = {"name": c["name"], "type": c["dtype"],
                    "n_distinct": c["n_distinct"]}
            if c["enum"]:
                item["all_values"] = c["enum"]
            elif c["samples"]:
                item["samples"] = [str(s)[:30] for s in c["samples"][:max_samples]]
            cols.append(item)
        tables.append({"table": tname,
                       "rows": info["rows"],
                       "level": _level_hint(tname),
                       "columns": cols})
    return {"tables": tables}


def _level_hint(tname):
    low = str(tname).lower()
    if "log" in low:
        return "日志表"
    if "fact" in low:
        return "事实表"
    if "dim" in low:
        return "维度表"
    return "业务表"


def llm_describe(schema, core, trace=None):
    """调云端 LLM 生成中文说明。失败返回 None（上层退回规则）。"""
    if not schema:
        return None
    try:
        if not core.llm_available():
            return None
    except Exception:
        return None

    if trace:
        trace("llm_describe: %d 张表 → %s"
              % (len(schema), core.LLM_CONFIG.get("model", "")))

    user = ("## 库结构（真实结构，不可改动）\n\n"
            # 不缩进：16649 → 11158 字符，省约 1/3 的 prompt token，
            # 实测云端延迟也明显下降。LLM 只读不写，压缩不影响正确性。
            + json.dumps(_llm_payload(schema), ensure_ascii=False,
                         separators=(",", ":")))
    try:
        # 超时必须自己控：core 默认 120s，实测云端偶发挂住不返回，
        # 那样一次导入会白等两分钟。catalog 的中文说明是可降级产物，
        # 超时就退回规则词典，绝不拖住「数据已经进库」这件事。
        reply = core._call_llm([
            {"role": "system", "content": _DESC_SYSTEM},
            {"role": "user", "content": user},
        ], timeout=DESC_LLM_TIMEOUT)
    except Exception as e:
        if trace:
            trace("llm_describe 失败，退回规则：%s" % e)
        return None

    data = core._extract_json(reply)
    if not isinstance(data, dict) or not isinstance(data.get("tables"), dict):
        if trace:
            trace("llm_describe 返回的 JSON 没有 tables，退回规则")
        return None
    return _validate_desc(data, schema, trace)


def _validate_desc(data, schema, trace=None):
    """只保留能对上真实表名/字段名的部分；LLM 编的一律丢弃。"""
    lower_tables = {t.lower(): t for t in schema}
    out = {}
    dropped_t, dropped_c = 0, 0
    for tname_in, tdata in (data.get("tables") or {}).items():
        if not isinstance(tdata, dict):
            continue
        real_t = (tname_in if tname_in in schema
                  else lower_tables.get(str(tname_in).lower()))
        if not real_t:
            dropped_t += 1
            continue
        cols_real = {c["name"] for c in schema[real_t]["cols"]}
        lower_cols = {c.lower(): c for c in cols_real}
        cols_out = {}
        for cname_in, desc in (tdata.get("columns") or {}).items():
            real_c = (cname_in if cname_in in cols_real
                      else lower_cols.get(str(cname_in).lower()))
            if not real_c:
                dropped_c += 1
                continue
            if isinstance(desc, dict):
                desc = desc.get("desc") or desc.get("comment") or ""
            desc = str(desc).strip().replace("|", "/").replace("\n", " ")
            if desc:
                cols_out[real_c] = desc[:40]
        zh = str(tdata.get("zh_desc") or "").strip().replace("|", "/").replace("\n", " ")
        kws = tdata.get("keywords") or []
        kws = ([str(k).strip() for k in kws if str(k).strip()]
               if isinstance(kws, list) else [])
        out[real_t] = {"zh_desc": zh[:MAX_ZH_DESC],
                       "keywords": kws[:MAX_KEYWORDS * 2],
                       "columns": cols_out}
    if trace and (dropped_t or dropped_c):
        trace("llm_describe 丢弃编造的 %d 张表 / %d 个字段" % (dropped_t, dropped_c))
    if not out:
        return None
    return out


# ---- 规则兜底：LLM 不可用/失败时也能产出可用的 zh_desc + keywords ----
def _rule_desc(table, info, core):
    zh_parts = [TOKEN_ZH[t] for t in _ordered_tokens(table) if t in TOKEN_ZH]
    zh_desc = "/".join(dict.fromkeys(zh_parts))[:MAX_ZH_DESC]
    if not zh_desc:
        zh_desc = "/".join(sorted(_tokens(table)))[:MAX_ZH_DESC] or table
    if "log" in str(table).lower():
        zh_desc = (zh_desc + "日志")[:MAX_ZH_DESC]
    cols = {}
    for c in info["cols"]:
        try:
            cols[c["name"]] = core.guess_column_comment(c["name"])[:40]
        except Exception:
            cols[c["name"]] = ""
    return {"zh_desc": zh_desc, "keywords": [], "columns": cols}


def _ordered_tokens(name):
    """按表名书写顺序返回 token（dim_customer → customer，不是集合乱序）。"""
    t = re.sub(r"^\d+_", "", str(name).lower())
    out = []
    for p in re.split(r"[_\-\s]+", t):
        if not p or p.isdigit() or p in _STOP_TOKENS:
            continue
        out.append(p)
    return out


def build_keywords(table, info, desc, core=None):
    """keywords = 英文 token + 中文业务词（LLM 的优先，规则补英文/字段词）。"""
    kws = []

    def add(k):
        k = str(k).strip()
        if not k or k in kws:
            return
        if k.replace(".", "").isdigit():
            return
        kws.append(k)

    for t in _ordered_tokens(table):
        add(t)
        # 单数化要克制：status → statu 这种噪声不能进 keywords。
        # 只对「真像复数」的词做，且单数形必须以 e/y 结尾才算（customers→customer）。
        if (t.endswith("s") and len(t) > 3 and not t.endswith("ss")
                and not t.endswith("us") and not t.endswith("is")):
            add(t[:-1])
        add(TOKEN_ZH.get(t, ""))
    add(table)

    for k in (desc or {}).get("keywords", []):
        add(k)

    # 中文补全：字段中文说明里 2~4 字的名词（客户姓名→客户、优惠金额→优惠/金额）
    for c in info["cols"]:
        cdesc = ((desc or {}).get("columns") or {}).get(c["name"], "")
        for w in re.split(r"[，,、/（）()\s]+", cdesc):
            w = w.strip()
            if not (2 <= len(w) <= 4) or re.search(r"[0-9]", w):
                continue
            if w.lower() in ("id", "no", "code", "sku"):   # 泛化词，检索无信息量
                continue
            add(w)

    kws = [k for k in kws if len(k) <= 20]
    return kws[:MAX_KEYWORDS]


# --------------------------------------------------------------------------
# 4. 渲染
# --------------------------------------------------------------------------
def _cell(v, cap=EACH_CAP):
    s = str(v).replace("|", "\\|").replace("\n", " ").replace("\r", " ").strip()
    return s[:cap]


def _values_cell(c):
    """「取值」列：枚举列列全部值，否则给 2 个样例；长内容按总字数裁剪。"""
    if c.get("enum"):
        vals = [_cell(v) for v in c["enum"]]
        joined = "、".join(vals)
        if len(joined) <= TOTAL_CAP:
            return joined
        out, acc = [], 0
        for v in vals:
            if acc + len(v) + 1 > TOTAL_CAP:
                break
            out.append(v)
            acc += len(v) + 1
        tail = " 等 %d 个" % len(vals) if len(out) < len(vals) else ""
        return ("、".join(out) + tail) if out else ""
    samples = c.get("samples") or []
    if samples:
        return " / ".join(_cell(s, 20) for s in samples[:2])
    return ""


def render_md(table, info, desc, pk, fks):
    """单表 .md，格式严格照契约第 7 节 / 现有 catalog 种子文件。"""
    lines = ["## %s（%d 行）" % (table, info["rows"])]
    if pk:
        lines.append("主键 %s" % pk)
    if fks:
        lines.append("外键 " + "；".join("%s→%s" % (col, parent) for col, parent in fks))
    lines.append("")
    lines.append("| 字段 | 类型 | 说明 | 取值 |")
    lines.append("|---|---|---|---|")
    col_desc = (desc or {}).get("columns") or {}
    for c in info["cols"]:
        d = col_desc.get(c["name"], "") or ""
        lines.append("| %s | %s | %s | %s |"
                     % (c["name"], c["dtype"], _cell(d, 40), _values_cell(c)))
    return "\n".join(lines) + "\n"


def render_relations(relations):
    """00_表间关系.md —— nl2s 的 selector.load_relations 靠它做外键补全。

    格式固定为  - 子表.列 = 父表.列，
    因为 nl2s 用正则 ^\\s*-\\s*([A-Za-z0-9_]+)\\.([A-Za-z0-9_]+)\\s*=\\s*([A-Za-z0-9_]+)\\. 解析。
    """
    if not relations:
        return ""
    lines = ["# 表间关系（JOIN 规则）", ""]
    for r in relations:
        lines.append("- %s.%s = %s.%s"
                     % (r["child"], r["column"], r["parent"], r["column"]))
    return "\n".join(lines) + "\n"


def build_index(db, schema, descs):
    tables = []
    for tname in sorted(schema):
        info = schema[tname]
        desc = (descs or {}).get(tname) or {}
        tables.append({
            "name": tname,
            "rows": info["rows"],
            "cols": len(info["cols"]),
            "zh_desc": desc.get("zh_desc") or tname,
            "keywords": desc.get("keywords") or [],
        })
    return {"db": db, "tables": tables}


RULES_LLM_TIMEOUT = 120
# 关闭开关：批量回归/离线环境不想为每条规则付两次 LLM 调用时设 E2S_LLM_RULES=0
USE_LLM_RULES = (os.environ.get("E2S_LLM_RULES") or "1").strip().lower() not in (
    "0", "false", "no", "off")
RULES_MAX = 8

# 生成阶段：只写"本库特有"的规则。
# 通用常识（只读/LIMIT/禁 SELECT */禁跨库）由代码统一处理，不让模型重复——
# 重复有两个坏处：占块、以及模型把自己抄错时没人能发现。
_RULES_SYSTEM = """你在为一个 MySQL 业务库编写「生成 SQL 时必须遵守的本库特有规则」。

只输出 JSON，不要任何解释：
{"rules":[{"id":"r1","text":"一句话规则","tables":["真实表名"],"columns":["表名.列名"]}]}

硬要求：
1. tables/columns 只能引用给定结构里**真实存在**的表名和列名；列一律写成 "表名.列名"
2. 不得编造字段，不得写结构里没有的枚举值
3. 只写本库特有的规则，不要写通用 SQL 常识（只读、LIMIT、禁止 SELECT *、禁止跨库，
   这些由系统统一处理；写进来只会稀释注意力）
4. 优先覆盖这几类：
   - 表之间应该怎么 JOIN（哪些键必须成对出现）
   - 状态/枚举字段怎么取值（哪些值算"已支付"）
   - 时间字段怎么过滤（哪个字段代表业务时间）
   - 哪些行必须排除（如 is_deleted=0）
   - 容易算错的口径（口径以给定 metrics 为准，不得改写）
5. 最多 8 条，每条一句话，能直接指导写 SQL
"""

# 审核阶段：换一个提示词/视角复核，专门找"结构上根本做不到"的规则。
_REVIEW_SYSTEM = """你是 SQL 规则审核员。给你真实库结构和一组候选规则，
逐条判断它能否在该结构上执行、是否与结构矛盾、是否空泛到没用。

只输出 JSON：
{"drop":[{"id":"r3","why":"引用了不存在的列"}],"keep":["r1","r2"]}

判断标准（满足任一条即 drop）：
- 引用了结构里不存在的表或列
- 与结构矛盾（例如说 status 只有 2 个值，实际有 5 个）
- 空泛到不指导写 SQL（如"注意数据质量"）
"""


def _rules_payload(schema):
    """喂给规则 LLM 的结构摘要：只给真实表/列/枚举，不给样例值（省 token）。"""
    tables = []
    for tname, info in schema.items():
        cols = []
        for c in info["cols"]:
            item = {"name": c["name"], "type": c["dtype"]}
            if c.get("enum"):
                item["values"] = c["enum"][:20]
            cols.append(item)
        tables.append({"table": tname, "rows": info.get("rows", 0), "columns": cols})
    return tables


def rule_refs_error(rule, schema):
    """程序核对：规则引用的表/列是否真实存在。返回错误说明，空串=通过。"""
    if not isinstance(rule, dict):
        return "规则不是对象"
    if not (rule.get("text") or "").strip():
        return "规则内容为空"
    for t in (rule.get("tables") or []):
        if t not in schema:
            return "表 %s 不存在" % t
    col_index = {t: {c["name"] for c in info["cols"]} for t, info in schema.items()}
    for c in (rule.get("columns") or []):
        c = str(c)
        if "." in c:
            t, col = c.split(".", 1)
            t = t.strip("` ")
            col = col.strip("` ")
            if t not in col_index:
                return "表 %s 不存在" % t
            if col not in col_index[t]:
                return "%s 没有列 %s" % (t, col)
        else:
            if not any(c in cols for cols in col_index.values()):
                return "列 %s 不存在" % c
    return ""


def llm_rules(schema, semantics, core, trace=None):
    """阶段一：结合真实结构 + 已有口径，让 LLM 生成候选规则。

    失败一律返回 []（导入不能因为"规则没生成出来"而失败）。
    """
    try:
        if not schema or not core.llm_available():
            return []
    except Exception:  # noqa: BLE001
        return []
    sem = semantics or {}
    user = ("## 真实库结构（唯一事实来源）\n"
            + json.dumps(_rules_payload(schema), ensure_ascii=False,
                         separators=(",", ":")))
    if sem.get("metrics"):
        # 只给指标名与公式，避免模型改写口径
        brief = [{"name": m.get("name"), "expr": m.get("expr")}
                 for m in sem["metrics"] if isinstance(m, dict)][:8]
        user += "\n\n## 已定义的指标口径（不得改写，只可引用）\n" \
                + json.dumps(brief, ensure_ascii=False, separators=(",", ":"))
    if sem.get("notes"):
        user += "\n\n## 人工维护的准则（优先级最高，不得违背）\n" \
                + json.dumps(sem["notes"], ensure_ascii=False)[:1200]
    user += "\n\n请输出本库特有的规则（最多 %d 条）。" % RULES_MAX
    try:
        reply = core._call_llm([
            {"role": "system", "content": _RULES_SYSTEM},
            {"role": "user", "content": user},
        ], timeout=RULES_LLM_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        if trace:
            trace("规则生成失败（不影响导入）：%s" % e)
        return []
    data = core._extract_json(reply)
    rules = (data or {}).get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, list):
        if trace:
            trace("规则生成返回的不是 rules 数组，跳过")
        return []
    out = []
    for i, r in enumerate(rules[:RULES_MAX * 2]):
        if not isinstance(r, dict):
            continue
        item = {"id": str(r.get("id") or ("r%d" % (i + 1))),
                "text": str(r.get("text") or "").strip(),
                "tables": [str(x) for x in (r.get("tables") or [])],
                "columns": [str(x) for x in (r.get("columns") or [])]}
        if item["text"]:
            out.append(item)
    return out[:RULES_MAX * 2]


def _drop_residue_rules(rules):
    """剔除引用了测试残留表的规则。返回 (kept, dropped)。

    残留表识别用名字前缀/后缀：t1_/t2_/tmp_/test_/_noise/_bak/_copy。
    只按**规则声明引用的表**判断，不扫正文——正文里可能顺带提到，
    但引用清单是程序核对过的那份，最可靠。
    """
    import re
    pat = re.compile(r"(t1_|t2_|tmp_|test_|tmp\d|_noise$|_bak$|_copy$)", re.I)
    kept, dropped = [], []
    for r in rules or []:
        tabs = [str(t) for t in ((r or {}).get("tables") or [])]
        bad = [t for t in tabs if pat.search(t)]
        if bad:
            dropped.append({"id": (r or {}).get("id"),
                            "text": (r or {}).get("text"),
                            "why": "引用了测试残留表：%s" % ",".join(bad)})
        else:
            kept.append(r)
    return kept, dropped


_MD_COL = re.compile(r"^\|\s*([A-Za-z_][A-Za-z0-9_]*)\s*\|")


def _md_columns(path):
    """从单表 .md 抠列名。

    只用于校验"旧规则的引用还在不在"，所以宁可少给也不误报：
    读不到文件返回空集合，调用方会把该表当成"结构未知"而跳过校验。
    不 import nl2s 的 catalog_fresh——e2s 不该反向依赖上层检索插件。
    """
    cols = set()
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                m = _MD_COL.match(ln.strip())
                if m and m.group(1) != "字段":
                    cols.add(m.group(1))
    except OSError:
        pass
    return cols


def _load_rule_file(path):
    """读已有 _rules.json 的 kept。坏了/没有都返回 []，绝不抛。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    kept = data.get("kept") if isinstance(data, dict) else None
    return [r for r in (kept or [])
            if isinstance(r, dict) and str(r.get("text") or "").strip()]


def _rule_refs_ok(rule, colmap):
    """规则声明的表/列是否仍存在。只核声明清单，不核正文语义。"""
    for t in (rule.get("tables") or []):
        if str(t) not in colmap:
            return False
    for c in (rule.get("columns") or []):
        c = str(c)
        if "." in c:
            t, col = c.split(".", 1)
            t, col = t.strip(chr(96) + " "), col.strip(chr(96) + " ")
            if t not in colmap or col not in colmap[t]:
                return False
        elif not any(c in cols for cols in colmap.values()):
            return False
    return True


def _merge_rules(old, new, colmap, limit=RULES_MAX):
    """旧规则优先，新规则补位；按正文去重；引用已失效的丢弃。

    为什么旧优先：旧规则是**已经进过 prompt、被业务验证过**的知识（JOIN 键、
    业务时间字段、is_deleted、销售额口径）。重新生成时 LLM 未必再造得出来，
    而新规则通常只覆盖本次导入的表。所以"保旧、补新、去重、校验"。

    去重用正文归一后的 hash，不用 id：id 是 r1..r8 的顺序号，每次生成都会重排。
    """
    out, seen, stale = [], set(), []
    for r in list(old) + list(new):
        txt = str(r.get("text") or "").strip()
        if not txt:
            continue
        key = re.sub(r"\s+", "", txt)
        if key in seen:
            continue
        if not _rule_refs_ok(r, colmap):
            stale.append({"id": r.get("id"), "text": txt,
                          "why": "引用在当前结构里已不存在"})
            continue
        seen.add(key)
        out.append(r)
    return out[:limit], stale


def _read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _write_rule_files(db_dir, rules):
    """把规则按「归属表」拆成 rules/<table>.json —— 派生视图，便于按表查阅。

    为什么不从这里读：truth 仍是 _rules.json（唯一写入者 = 本模块）。
    派生文件只在内容变化时才重写，所以磁盘上是增量的，不会每次导入全库抖动。
    多表规则归到它声明的第一张表，正文里仍写着全部涉及的表。
    """
    rdir = os.path.join(db_dir, "rules")
    try:
        os.makedirs(rdir, exist_ok=True)
    except OSError:
        return 0
    per, glob = {}, []
    for r in (rules or []):
        tabs = [str(t) for t in (r.get("tables") or []) if str(t)]
        if not tabs:
            glob.append(r)
        else:
            per.setdefault(tabs[0], []).append(r)
    written = 0
    for name, rs in list(per.items()) + [("_global", glob)]:
        path = os.path.join(rdir, name + ".json")
        body = json.dumps({"table": name, "rules": rs},
                          ensure_ascii=False, indent=2) + "\n"
        if _read_text(path) != body:
            try:
                _atomic_write(path, body)
                written += 1
            except OSError:
                pass
    return written


def review_rules(rules, schema, core, trace=None):
    """阶段二：代码核对引用 + 另一个 LLM 复核语义，返回 (kept, dropped)。"""
    kept, dropped = [], []
    for r in rules or []:
        why = rule_refs_error(r, schema)
        if why:
            dropped.append({"id": r.get("id"), "text": r.get("text"), "why": why})
        else:
            kept.append(r)
    if not kept:
        return kept, dropped
    try:
        if not core.llm_available():
            return kept, dropped
    except Exception:  # noqa: BLE001
        return kept, dropped

    user = ("## 真实库结构\n"
            + json.dumps(_rules_payload(schema), ensure_ascii=False,
                         separators=(",", ":"))
            + "\n\n## 候选规则\n"
            + json.dumps(kept, ensure_ascii=False, separators=(",", ":")))
    try:
        reply = core._call_llm([
            {"role": "system", "content": _REVIEW_SYSTEM},
            {"role": "user", "content": user},
        ], timeout=RULES_LLM_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        if trace:
            trace("规则复核失败，保留程序核对通过的 %d 条：%s" % (len(kept), e))
        return kept, dropped

    data = core._extract_json(reply)
    drop_list = (data or {}).get("drop") if isinstance(data, dict) else None
    if not isinstance(drop_list, list):
        if trace:
            trace("复核返回无法解析，按程序核对结果保留 %d 条" % len(kept))
        return kept, dropped
    bad = {}
    for d in drop_list:
        if isinstance(d, dict):
            bad[str(d.get("id") or "")] = str(d.get("why") or "")
    if not bad:
        return kept, dropped
    final = []
    for r in kept:
        rid = str(r.get("id") or "")
        if rid in bad:
            dropped.append({"id": rid, "text": r.get("text"),
                            "why": "复核不通过：" + (bad[rid] or "与结构不符")})
        else:
            final.append(r)
    if trace:
        trace("规则复核：保留 %d 条，剔除 %d 条" % (len(final), len(dropped)))
    return final, dropped


def build_chunks(db, schema, descs, semantics=None, index_tables=None, rules=None):
    """把 schema/口径/红线切成检索用的小块（给向量库）。

    为什么不整份 schema 当一个块：实测整份塞回 prompt 会被截断（num_ctx=4096
    下截断 65%），模型开始编列名。切块后按需取用，是同一个教训的另一半。

    四类块：
      table   —— 表级：表名 + 中文说明 + 关键词 + 字段摘要（选表用）
      metric  —— 指标口径：同义词/表达式/过滤/反例（生成条件用）
      redline —— 红线：只读、LIMIT、不许省略实体条件、口径禁止事项
    column 级不单独切：字段已经在 table 块的摘要里，再切一层只会让块数翻十倍，
    而 prompt 里的精确字段仍从 md 读取（那里是权威）。
    """
    out = []
    for tname in sorted(schema):  # 本次重建的表：带字段明细
        info = schema[tname] or {}
        desc = (descs or {}).get(tname) or {}
        cols = info.get("cols") or []
        zh = (desc.get("zh_desc") or "").strip()
        kws = [k for k in (desc.get("keywords") or []) if k][:12]
        col_brief = []
        for c in cols[:20]:
            cn = c.get("name") or ""
            ct = c.get("dtype") or ""
            cd = ((desc.get("columns") or {}).get(cn) or "").strip()
            col_brief.append("%s(%s)%s" % (cn, ct, ("：" + cd) if cd else ""))
        text = "表 %s%s｜%d 行 / %d 列｜字段：%s" % (
            tname, ("（%s）" % zh) if zh else "", int(info.get("rows") or 0),
            len(cols), "、".join(col_brief)[:600])
        if kws:
            text += "｜关键词：%s" % "、".join(kws)
        out.append({"kind": "table", "table_name": tname, "heading": tname,
                    "text": text,
                    "payload": json.dumps({"name": tname, "zh_desc": zh,
                                           "rows": info.get("rows")},
                                          ensure_ascii=False)})

    # 同一库里没被本次导入的表：用 _index.json 的粗信息补一块，
    # 否则"只导一张新表"会让整库选表向量丢一半。
    seen = set(schema)
    for t in (index_tables or []):
        name = t.get("name")
        if not name or name in seen:
            continue
        out.append({"kind": "table", "table_name": name, "heading": name,
                    "text": "表 %s%s｜%d 行 / %d 列｜关键词：%s" % (
                        name, ("（%s）" % (t.get("zh_desc") or ""))
                        if t.get("zh_desc") else "",
                        int(t.get("rows") or 0), int(t.get("cols") or 0),
                        "、".join(t.get("keywords") or []) or "—"),
                    "payload": json.dumps({"name": name,
                                           "zh_desc": t.get("zh_desc") or "",
                                           "rows": t.get("rows")},
                                          ensure_ascii=False)})

    sem = semantics or {}
    for m in (sem.get("metrics") or []):
        if not isinstance(m, dict):
            continue
        syn = [s for s in (m.get("synonyms") or []) if s]
        parts = ["指标 %s" % (m.get("name") or m.get("key") or "")]
        if syn:
            parts.append("同义词：%s" % "、".join(syn[:12]))
        if m.get("expr"):
            parts.append("口径：%s" % m["expr"])
        if m.get("base"):
            parts.append("主表：%s" % m["base"])
        if m.get("filters"):
            parts.append("过滤：%s" % "；".join(m["filters"][:8]))
        if m.get("unit"):
            parts.append("单位：%s" % m["unit"])
        if m.get("dims"):
            parts.append("可用维度：%s" % "、".join(m["dims"][:10]))
        for ce in (m.get("counter_examples") or [])[:3]:
            if isinstance(ce, dict) and ce.get("q"):
                parts.append("易混：%s → %s" % (ce.get("q"), ce.get("a") or ""))
        out.append({"kind": "metric", "table_name": "",
                    "heading": "metric:%s" % (m.get("key") or m.get("name")),
                    "text": "｜".join(parts),
                    "payload": json.dumps(m, ensure_ascii=False)})

    groups = sem.get("status_groups") or {}
    if isinstance(groups, dict) and groups:
        out.append({"kind": "metric", "table_name": "", "heading": "status_groups",
                    "text": "状态分组：" + "；".join(
                        "%s = %s" % (k, "/".join(v) if isinstance(v, list) else v)
                        for k, v in list(groups.items())[:12]),
                    "payload": json.dumps(groups, ensure_ascii=False)})

    # 本库特有规则（LLM 生成 + 双重复核通过的才会到这里）
    for r in (rules or []):
        tabs = "、".join(r.get("tables") or []) or "全库"
        out.append({"kind": "rule", "table_name": "",
                    "heading": "rule:%s" % (r.get("id") or ""),
                    "text": "规则（涉及 %s）：%s" % (tabs, r.get("text") or ""),
                    "payload": json.dumps(r, ensure_ascii=False)})

    # 红线：代码层的硬规则 + 语义层里的业务注意事项，合成一条
    lines = ["只读查询：禁止 INSERT / UPDATE / DELETE / DDL",
             "查询必须带 LIMIT，禁止跨库",
             "结果为空时不得省掉实体过滤条件（否则拿全库总数冒充）"]
    notes = sem.get("notes")
    if isinstance(notes, list):
        lines += [str(x) for x in notes[:10] if str(x).strip()]
    elif isinstance(notes, str) and notes.strip():
        lines.append(notes.strip())
    out.append({"kind": "redline", "table_name": "", "heading": "redlines",
                "text": "本库查询红线：" + "；".join(lines),
                "payload": json.dumps(lines, ensure_ascii=False)})
    return out


def render_prompt_md(db, index_tables, semantics=None):
    """生成 SQL-LLM 用的「查询须知」成品（结构 + 口径 + 红线）。

    注意：这份文件**不整份塞进 prompt**——实测 8000+ 字符会被 num_ctx 截断，
    模型开始编列名。它是给人看的说明 + 切块的源文本，真正喂模型的是
    按需召回的那几块。
    """
    sem = semantics or {}
    lines = ["# %s 查询须知" % db, "",
             "> 自动生成（e2s），改口径请改 data/semantics/%s.json 后重新导入。" % db,
             "", "## 表", ""]
    for t in index_tables or []:
        lines.append("- **%s**%s — %s 行 / %s 列" % (
            t.get("name") or "",
            ("（%s）" % t["zh_desc"]) if t.get("zh_desc") else "",
            t.get("rows") or 0, t.get("cols") or 0))
    metrics = sem.get("metrics") or []
    if metrics:
        lines += ["", "## 口径", ""]
        for m in metrics:
            if not isinstance(m, dict):
                continue
            seg = "- **%s**" % (m.get("name") or m.get("key") or "")
            if m.get("synonyms"):
                seg += "（%s）" % "、".join(m["synonyms"][:8])
            if m.get("expr"):
                seg += "：`%s`" % m["expr"]
            if m.get("filters"):
                seg += "；过滤 %s" % "；".join(m["filters"][:6])
            lines.append(seg)
    groups = sem.get("status_groups") or {}
    if isinstance(groups, dict) and groups:
        lines += ["", "## 状态分组", ""]
        for k, v in list(groups.items())[:12]:
            lines.append("- %s = %s" % (k, "/".join(v) if isinstance(v, list) else v))
    lines += ["", "## 红线", "",
              "- 只读查询：禁止 INSERT / UPDATE / DELETE / DDL",
              "- 必须带 LIMIT，禁止跨库",
              "- 结果为空时不得省掉实体过滤条件（否则拿全库总数冒充）"]
    notes = sem.get("notes")
    if isinstance(notes, list):
        lines += ["- %s" % x for x in notes[:10] if str(x).strip()]
    elif isinstance(notes, str) and notes.strip():
        lines.append("- %s" % notes.strip())
    return "\n".join(lines) + "\n"


def merge_index(index_path, new_index, replaced):
    """把本次重建的表合并进已有 _index.json，别把其它表抹掉。

    为什么必须有：plugin.py 调 generate(tables=[新导入的表]) 时，
    schema 被过滤成只剩这些表，build_index 也只包含它们。
    直接覆盖 _index.json 会让「往已有库再导一张表」把这个库其它表的索引全部清空——
    而 nl2s 的 columns.check_tables 正是拿 _index.json 当权威表清单，
    于是别的表会被判成「不存在」，问数直接失败（实测可复现）。

    replaced: 本次重新生成过的表名集合（它们的旧条目作废，用新的）。
    """
    if not os.path.isfile(index_path):
        return new_index
    try:
        with open(index_path, encoding="utf-8") as f:
            old = json.load(f)
    except (OSError, ValueError):
        return new_index
    kept = {t.get("name"): t for t in (old.get("tables") or [])
            if t.get("name") and t.get("name") not in set(replaced)}
    for t in (new_index.get("tables") or []):
        kept[t.get("name")] = t
    return {"db": new_index.get("db") or old.get("db"),
            "tables": [kept[k] for k in sorted(kept)]}


# --------------------------------------------------------------------------
# 5. 总入口
# --------------------------------------------------------------------------
def generate(core, db, catalog_dir, tables=None, trace=None, use_llm=True,
             engine=None, semantics=None):
    """读库 → 写 catalog。返回 {catalog_path, index_path, md_files, tables, ...}。"""
    own_engine = engine is None
    if own_engine:
        engine = core.make_engine(None)
    try:
        schema = collect(engine, db)
        if tables:
            keep = set(tables)
            schema = {t: v for t, v in schema.items() if t in keep}
        if not schema:
            return {"catalog_path": os.path.join(catalog_dir, db),
                    "index_path": None, "md_files": [], "tables": [],
                    "relations": [], "llm_used": False}

        # --- 事实：主键/外键（程序）
        relations = detect_relations(schema, core)
        pk_of, fk_of = {}, {}
        for tname, info in schema.items():
            pk_of[tname] = detect_pk(tname, info)
        for r in relations:
            fk_of.setdefault(r["child"], []).append((r["column"], r["parent"]))

        # --- 中文说明：LLM 优先，失败逐表退回规则
        llm_desc = None
        if use_llm:
            try:
                llm_desc = llm_describe(schema, core, trace=trace)
            except Exception as e:   # 兜底：绝不因为 LLM 失败而丢 catalog
                if trace:
                    trace("llm_describe 异常：%s" % e)
                llm_desc = None

        descs = {}
        for tname, info in schema.items():
            rule = _rule_desc(tname, info, core)
            if llm_desc and tname in llm_desc:
                d = llm_desc[tname]
                merged_cols = dict(rule["columns"])
                merged_cols.update(d.get("columns") or {})
                descs[tname] = {
                    "zh_desc": d.get("zh_desc") or rule["zh_desc"],
                    "keywords": [],
                    "columns": merged_cols,
                }
            else:
                descs[tname] = rule

        for tname, info in schema.items():
            descs[tname]["keywords"] = build_keywords(tname, info, descs[tname])

        # --- 落盘
        db_dir = os.path.join(catalog_dir, db)
        os.makedirs(db_dir, exist_ok=True)

        index = build_index(db, schema, descs)
        index_path = os.path.join(db_dir, "_index.json")
        # 只重建了部分表时必须合并，否则这个库其它表的索引会被清空
        if tables:
            index = merge_index(index_path, index, replaced=set(schema))
        _atomic_write(index_path, json.dumps(index, ensure_ascii=False, indent=2) + "\n")

        md_files = []
        for tname in sorted(schema):
            md = render_md(tname, schema[tname], descs[tname],
                           pk_of.get(tname, ""), fk_of.get(tname, []))
            p = os.path.join(db_dir, tname + ".md")
            _atomic_write(p, md)
            md_files.append(p)

        rel_md = render_relations(relations)
        rel_path = os.path.join(db_dir, "00_表间关系.md")
        # 局部重建时 relations 只覆盖本次的表；已有关系文档是人工整理过的，
        # 用子集覆盖会把其它表的关联关系抹掉。只在「全量重建」或「首次生成」时写。
        if rel_md and (not tables or not os.path.exists(rel_path)):
            _atomic_write(os.path.join(db_dir, "00_表间关系.md"), rel_md)

        # --- 本库特有规则：生成 → 代码核对 → 换一个 LLM 复核 ---
        # 两道关都过才进知识库。宁可少几条，也不要让编造字段的规则进检索。
        rules, dropped_rules = [], []
        if use_llm and USE_LLM_RULES:
            try:
                cand = llm_rules(schema, semantics, core, trace=trace)
                if cand:
                    rules, dropped_rules = review_rules(cand, schema, core,
                                                        trace=trace)
            except Exception as e:  # noqa: BLE001
                if trace:
                    trace("规则生成/复核异常，本次不带规则：%s" % e)

        # 第三道关：剔除引用"测试残留表"的规则（2026-11-22 加）。
        # 为什么前两道拦不住：review_rules 只核对 schema 里存不存在，
        # 而历史测试导入确实在库里留下了 t1_header_noise 这类表——它存在，
        # 引用校验就能过；但 LLM 会围绕它编出"禁止与事实表 JOIN"这种规则，
        # 语义上说得通，实际是把测试垃圾当业务知识写进红线。
        # 这些规则会进 nl2s 的固定注入 prompt，影响每一次生成，必须挡住。
        rules, dropped_residue = _drop_residue_rules(rules)
        if dropped_residue:
            dropped_rules = list(dropped_rules or []) + dropped_residue
            if trace:
                trace("剔除 %d 条引用测试残留表的规则" % len(dropped_residue))

        # 2026-11-24 修：旧实现直接覆盖 _rules.json —— 局部导入时只按新表生成规则，
        # 会把本库既有的业务规则（JOIN 键、业务时间字段、is_deleted、销售额口径）
        # 整份冲掉；LLM 不可用时甚至写成空。改成"读旧 → 校验引用 → 去重合并 → 落盘"。
        rules_path = os.path.join(db_dir, "_rules.json")
        old_rules = _load_rule_file(rules_path)
        # 校验用列清单：本次 schema（有列）+ 其余表的 md（抠列名）
        colmap = {t: {c["name"] for c in (info.get("cols") or [])}
                  for t, info in schema.items()}
        need = [str(t.get("name") or "") for t in (index["tables"] or [])]
        need += [str(t) for r in old_rules for t in (r.get("tables") or [])]
        for name in need:
            if not name or name in colmap:
                continue
            cols = _md_columns(os.path.join(db_dir, name + ".md"))
            if cols:
                colmap[name] = cols
        rules, stale_rules = _merge_rules(old_rules, rules, colmap)
        dropped_rules = list(dropped_rules or []) + stale_rules
        if stale_rules and trace:
            trace("规则合并：保留旧 %d 条，丢弃引用失效 %d 条"
                  % (len(old_rules), len(stale_rules)))

        # 知识块在这里产出（schema/descs/index 都在手上，不用回读 md）
        chunks = build_chunks(db, schema, descs, semantics=semantics,
                              index_tables=index["tables"], rules=rules)
        # 规则落盘：可审计、可复用，也方便人工改写后再导入
        try:
            _atomic_write(rules_path, json.dumps(
                {"db": db, "generated": bool(rules or dropped_rules),
                 "kept": rules, "dropped": dropped_rules},
                ensure_ascii=False, indent=2) + "\n")
            # 派生视图：按表拆文件，内容没变就不写（增量）。
            _write_rule_files(db_dir, rules)
        except Exception as e:  # noqa: BLE001
            if trace:
                trace("_rules.json 写入失败：%s" % e)
            rules_path = ""
        # 成品 prompt（人看的说明 + 切块源文本），不整份进模型
        prompt_path = os.path.join(db_dir, "_prompt.md")
        try:
            _atomic_write(prompt_path,
                          render_prompt_md(db, index["tables"], semantics))
        except Exception as e:  # noqa: BLE001
            if trace:
                trace("_prompt.md 写入失败：%s" % e)
            prompt_path = ""
        return {"catalog_path": db_dir, "index_path": index_path,
                "prompt_path": prompt_path,
                "md_files": md_files,
                "tables": [dict(t) for t in index["tables"]],
                "relations": relations,
                "chunks": chunks,
                "rules_path": rules_path,
                "rules": {"kept": len(rules),
                          "dropped": len(dropped_rules),
                          "items": rules},
                "llm_used": bool(llm_desc)}
    finally:
        if own_engine:
            try:
                engine.dispose()
            except Exception:
                pass


def _atomic_write(path, text):
    """先写临时文件再替换，避免 nl2s 读到半个文件。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)
