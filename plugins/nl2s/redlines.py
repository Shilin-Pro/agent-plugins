# -*- coding: utf-8 -*-
"""业务红线：**固定注入** SQL prompt，不依赖检索命中。

为什么必须固定（2026-11-22 实测）
--------------------------------
以前红线只通过 glossary 通道进入 prompt，而 glossary 靠"词条字面子串命中"：
  「各品牌的销售额」   → 命中「销售额」→ 红线进了 prompt ✅
  「各个品牌卖出去多少钱」→ 一个字都没匹配上 → redlines 为空 ❌
                          → 模型用 quantity*unit_price 硬凑，数值错但不报错

同一份知识，换个说法就失效，这是不可接受的。红线是**硬约束**，
不是"检索到才生效"的参考知识，所以改成每次拼 prompt 都固定带上。

内容来源
--------
1. 语义层 `data/semantics/<db>.json`：
   - `status_groups`：状态组 → 展开成完整枚举（这是"口径唯一源"）
   - `metrics[].filters`：指标自带过滤（is_deleted=0 等）
2. 代码里的通用红线（与具体库无关的教训）

预算
----
默认 ≤700 字符（`NL2S_REDLINE_BUDGET`）。不能无限长：prompt 总预算 6000，
表结构才是主体，红线挤掉字段说明就本末倒置（实测 2000 时代踩过）。
"""
import json
import os
import re

# 红线预算：默认 2400 字符（占 MAX_PROMPT_CHARS=6000 的 40%）。
#
# 为什么不压到 700/1400（2026-11-22 实测）：
#   excel_import 7 条专属规则 + 5 条通用 + 5 个状态组 = 1372 字符；
#   换一张表更多的库（比如带 20 张表的 ERP），e2s 生成的规则会明显变长
#   （RULES_MAX=8 条，每条形如"xx 必须通过 a.b = c.d 关联"约 80~120 字），
#   1400 会开始丢尾部状态组——而状态组恰恰是最不能丢的口径。
# 2400 的依据：8 条规则 × 平均 130 字 ≈ 1040，+ 通用红线 350，
#   + 状态组 5~8 个 × 90 ≈ 700，仍有余量；同时表结构还能留 3000+ 字符。
# 真换到超大库仍不够时，用 NL2S_REDLINE_BUDGET 调，不必改代码。
_REDLINE_BUDGET = 2400
_GROUP_ORDER = ("paid", "completed", "refund_done", "cancelled", "pending")

# 与具体库无关的通用红线：只讲**原理**，不写字段名。
# 为什么不能写字段名（2026-11-22 自省）：原文里写死了 excel_import 的
# `line_amount`，换到 demo_aftersale 就成了"引用了一个不存在的列"。
# 业务字段名属于**该库的知识**，必须来自 catalog/semantics，不能进通用规则。
GENERAL_REDLINES = (
    "① 聚合别跨粒度：对订单级（主表）字段求和时不要 JOIN 明细表，"
    "否则会按明细行数重复计数（实测虚高 34%）。按商品/条目维度拆分时，"
    "改用明细表自己的金额列（见下方「本库专属规则」）。",
    "② 状态过滤必须完整照抄下面的状态组，不要在组里自己删减"
    "（少一个值就少算，且不报错）。",
    "③ 问题要求状态过滤时，绝不能因为「取值」列里找不到就省掉该条件"
    "——那会拿全库总数冒充。",
    "④ 只用给出的表和字段；JOIN 只用「表间关系」里的条件，不要猜 ON。",
    "⑤ GROUP BY 的列必须出现在 SELECT 里；问「各 X」要带上 X 列和聚合值。",
)


# 明显是测试/临时残留的表名前缀：它们可能真实存在于库里（测试导入留下的），
# 但不是业务表，绝不能进红线（实测：t1_header_noise 被 LLM 写成一条"规则"，
# 内容是"禁止与事实表 JOIN"——听起来合理，实际是把测试垃圾当业务知识）。
_RESIDUE_TABLE = re.compile(
    r"(t1_|t2_|tmp_|test_|tmp\d|^demo_tmp|_noise$|_bak$|_copy$)", re.I)


def _is_residue_table(name):
    return bool(_RESIDUE_TABLE.search(str(name or "")))


def load_db_rules(db, catalog_dir=None, tables=None):
    """读 e2s 生成的**该库专属规则** `data/catalog/<db>/_rules.json`。

    tables 给定时只返回"和这些表有关"的规则（声明的 tables 有交集，或规则本身
    是全局的、没声明表）。不给定则全量——保持老调用方兼容。
    为什么按表过滤：规则越来越多之后，把 20 张表的规则全塞进一次 prompt 既浪费
    预算又会稀释注意力；选表结果已经确定，按表取是确定性的，不依赖检索召回。

    e2s 在导入时会跑两道关（LLM 生成 → 另一轮 LLM 复核 + 编造引用核对），
    通过后才落盘到 kept。这些规则是"本库特有"的（通用常识由代码统一处理，
    不让模型重复），正好是固定注入最该带的内容。
    读不到返回 []（老库/没跑过规则生成），绝不抛异常。
    """
    root = catalog_dir or os.environ.get("CATALOG_DIR")
    if not root:
        try:
            from orchestrator import paths
            root = paths.CATALOG_DIR
        except Exception:  # noqa: BLE001
            here = os.path.dirname(os.path.abspath(__file__))
            root = os.path.join(os.path.dirname(os.path.dirname(here)),
                                "data", "catalog")
    p = os.path.join(root, db, "_rules.json")
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    kept = data.get("kept") if isinstance(data, dict) else None
    out = []
    for r in kept or []:
        if isinstance(r, dict):
            txt = str(r.get("text") or r.get("rule") or "").strip()
            tabs = [str(t) for t in (r.get("tables") or [])]
        else:
            txt = str(r or "").strip()
            tabs = []
        if not txt:
            continue
        # 引用测试残留表的规则一律不进 prompt（读时兜底，防止旧 _rules.json 里带着）
        if any(_is_residue_table(t) for t in tabs):
            continue
        # 按表过滤：声明了表且与本次选中的表无交集 → 这条规则这次用不到
        if tables is not None and tabs and not (set(tabs) & set(tables)):
            continue
        out.append(txt)
    return out[:8]


def _env_int(name, default, lo, hi):
    try:
        return max(lo, min(hi, int(os.environ.get(name) or default)))
    except (TypeError, ValueError):
        return default


def budget():
    return _env_int("NL2S_REDLINE_BUDGET", _REDLINE_BUDGET, 0, 3000)


def _semantics_path(db, semantics_dir=None):
    root = semantics_dir or os.environ.get("SEMANTICS_DIR")
    if not root:
        here = os.path.dirname(os.path.abspath(__file__))
        root = os.path.join(os.path.dirname(os.path.dirname(here)),
                            "data", "semantics")
    return os.path.join(root, "%s.json" % db)


def load_semantics(db, semantics_dir=None):
    """读语义层；读不到返回 None（红线退化为只剩通用规则，不阻塞）。"""
    try:
        with open(_semantics_path(db, semantics_dir), encoding="utf-8") as f:
            sem = json.load(f)
    except (OSError, ValueError):
        return None
    return sem if isinstance(sem, dict) else None


def status_lines(sem):
    """把 status_groups 展开成"组名 = 完整枚举"的行。

    只输出**能确定列名**的组：语义层里 groups 不带列信息，
    所以从 metrics[].filters 的 `{status:x}` 占位符反推它作用在哪一列，
    反推不到就不写列名（宁可不写，也不写错列）。
    """
    groups = (sem or {}).get("status_groups") or {}
    if not groups:
        return []
    # 反推 group → 列名
    col_of = {}
    for m in (sem or {}).get("metrics") or []:
        for flt in (m.get("filters") or []):
            mm = re.search(r"(\w+)\s+IN\s+\{status:([a-z0-9_]+)\}", str(flt), re.I)
            if mm:
                col_of.setdefault(mm.group(2), mm.group(1))
    out = []
    order = [g for g in _GROUP_ORDER if g in groups]
    order += [g for g in groups if g not in order]
    for g in order:
        vals = groups[g]
        if not isinstance(vals, list) or not vals:
            continue
        col = col_of.get(g)
        shown = "/".join(str(v) for v in vals)
        if col:
            out.append("`%s` = %s → 必须写成 `%s` IN (%s)"
                       % (g, shown, col,
                          ",".join("'%s'" % v for v in vals)))
        else:
            out.append("%s → %s" % (g, shown))
    return out


def build(db, semantics_dir=None, include_general=True, catalog_dir=None,
          tables=None):
    """生成红线文本。返回 (text, meta)。text 为空串表示无红线。

    组装顺序（按"换库后仍然成立"的稳定性递减）：
      1. 通用红线（与库无关的原理）
      2. 该库专属规则（e2s 生成+复核的 _rules.json）
      3. 状态组（口径唯一源，带真实列名）

    截断策略：**从尾部丢，但状态组位置特殊**。
    状态组是口径唯一源，丢了会让模型自己拼状态（实测漏 `paid` 导致少算 16%），
    所以截断时先丢"本库专属规则里靠后的",最后才动状态组。
    """
    sem = load_semantics(db, semantics_dir)
    n_general = len(GENERAL_REDLINES) if include_general else 0
    db_rules = load_db_rules(db, catalog_dir, tables=tables)
    groups = status_lines(sem)
    cap = budget()

    def assemble(gen_n, rule_n, group_n):
        lines = []
        if gen_n:
            lines.extend(GENERAL_REDLINES[:gen_n])
        if rule_n:
            lines.append("本库专属规则（e2s 生成并经复核）：")
            lines.extend("  · " + r for r in db_rules[:rule_n])
        if group_n:
            lines.append("状态组（口径唯一来源，照抄完整集合）：")
            lines.extend("  · " + g for g in groups[:group_n])
        return "\n".join(lines)

    text = assemble(n_general, len(db_rules), len(groups))
    if len(text) <= cap:
        return text, {"chars": len(text), "status_groups": len(groups),
                      "db_rules": len(db_rules), "general": n_general,
                      "truncated": False, "budget": cap}
    if cap <= 0:
        return "", {"chars": 0, "status_groups": 0, "db_rules": 0,
                    "general": 0, "truncated": True, "budget": cap}

    # 超预算时的收缩顺序，按"换库后仍然成立"的稳定性排列：
    #   1. 先丢本库专属规则（库特异，丢了只是少了些提示）
    #   2. 再丢状态组尾部（口径源，但少几组总比没有规则强）
    #   3. **最后才丢通用红线**——它们是跨库原理，且是 ①②③ 这几条
    #      真正防止"聚合跨粒度/漏状态"的关键约束
    rule_n, group_n, gen_n = len(db_rules), len(groups), n_general
    while len(text) > cap:
        if rule_n > 0:
            rule_n -= 1
        elif group_n > 1:
            group_n -= 1
        elif gen_n > 1:
            gen_n -= 1
        else:
            break
        text = assemble(gen_n, rule_n, group_n)
    return text, {"chars": len(text), "status_groups": group_n,
                  "db_rules": rule_n, "general": gen_n,
                  "truncated": True, "budget": cap}


def inject(prompt, db, semantics_dir=None, catalog_dir=None, tables=None):
    """把红线插到 prompt 的规则区之后、表结构之前。

    插在表结构**前面**的原因：模型按顺序读，红线在前更容易被遵守；
    而且表结构很长，放后面容易被"淹没"。

    tables：本次选中的表。给定后只注入和这些表相关的本库规则（按表取，不靠检索）。
    """
    text, meta = build(db, semantics_dir, catalog_dir=catalog_dir, tables=tables)
    if not text:
        return prompt, meta
    block = "\n### 业务红线（必须遵守，优先级高于下面的表结构说明）\n%s\n" % text
    # 优先插在「表结构（」之前；找不到就追加到末尾
    mark = "表结构（"
    idx = prompt.find(mark)
    if idx > 0:
        return prompt[:idx] + block + "\n" + prompt[idx:], meta
    return prompt + block, meta
