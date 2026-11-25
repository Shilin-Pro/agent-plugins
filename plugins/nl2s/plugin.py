# -*- coding: utf-8 -*-
"""nl2s：自然语言 → SQL → 执行 → 结果行。

四个阶段各自独立成函数，便于单独测试：
  a) selector.select_tables(question, index)     纯 Python BM25，绝不调 LLM，<200ms
  b) prompt_builder.build_prompt(...)            只拼选中的 1~3 张表 .md，<2000 字符
  c) guard.guard_sql(sql)                        单条 SELECT 白名单 + 自动补 LIMIT
  d) db.execute(sql, db, max_rows)               只读执行，返回 list[dict]

纠错回路：执行失败 → 把（原 SQL + 真实错误 + 表结构）给模型重写**一次**，
仍失败返回 SQL_FAILED（contract 第 8 节：纠错重试最多 1 次）。
"""
import json
import os
import time

from . import columns as colmod
from . import empty_repair
from . import faq as faqmod
from . import guard, prompt_builder, selector
from . import primary_arbiter as arbiter
from . import redlines
from . import reflect as reflectmod
from . import sql_review
from . import verify as verifymod
from . import db as dbmod
from . import metrics as metricmod
from .compat import guarded, MANIFEST, ERRORS

# 表结构知识 RAG 开关（默认开；NL2S_SCHEMARAG=0 可关，便于 A/B 对比）
def schemarag_enabled():
    return os.environ.get("NL2S_SCHEMARAG", "1") not in ("0", "false", "False")


def srag_budget():
    """注入 prompt 的表结构知识字符预算。

    随 MAX_PROMPT_CHARS（默认 6000）一起放宽到 900：够放 3~4 条完整
    红线/口径，仍不到总预算的 1/6，不会挤压表结构。
    """
    try:
        return max(0, int(os.environ.get("NL2S_SCHEMARAG_BUDGET") or 900))
    except (TypeError, ValueError):
        return 900

PLUGIN = "nl2s"
VERSION = "1.3.0"

DEFAULT_MAX_ROWS = 100
SELECT_BUDGET_MS = 200       # 选表预算
LLM_TIMEOUT_S = 90           # 单次 SQL 生成超时（V4.1 Flash 推理更长，60s 会超时）
MAX_REPAIR = 1               # 纠错重试最多 1 次

SQL_SYSTEM = ("你是严谨的 MySQL 分析师。只输出一条可执行的 SELECT 语句，"
              "不解释、不寒暄、不使用 markdown 代码块。"
              "统计一级/二级分类时，必须用 WITH RECURSIVE 沿 parent_id 递归上卷到目标层级；"
              "只 JOIN 一次 parent 会漏掉更深层子分类下的商品/订单。"
              "相对时间（最近N天/上月/今年）必须以数据里对应时间列的 MAX 值为基准，"
              "不要用 NOW()/CURDATE()/CURRENT_DATE()，否则历史数据会返回 0 行。")


# ---------------------------------------------------------------- 环境
_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.dirname(os.path.dirname(_HERE))       # agent-plugins/
# 契约第 7 节约定的 catalog 根目录；ctx 没给时用它。换目录用 CATALOG_DIR 覆盖。
DEFAULT_CATALOG_DIR = (os.environ.get("CATALOG_DIR")
                       or os.path.join(_AGENT_ROOT, "data", "catalog"))


def _catalog_dir(ctx):
    d = (ctx or {}).get("catalog_dir")
    return d or DEFAULT_CATALOG_DIR


def _trace(ctx, msg):
    fn = (ctx or {}).get("trace")
    if callable(fn):
        try:
            fn(msg)
        except Exception:
            pass


def _deadline_reached(t0, timeout_s):
    return (time.time() - t0) > max(1, int(timeout_s))


def _allowed_dbs(db):
    """SQL 允许访问的库：当前库 + NL2S_EXTRA_DBS。

    以前 guard 是纯黑名单，`SELECT * FROM other_db.salary` 能直接通过
    （只被补了个 LIMIT）——那是合法的读，只是读错了库（审计 P1 #4）。
    """
    extra = (os.environ.get("NL2S_EXTRA_DBS") or "").replace(",", ";")
    return [db] + [x.strip() for x in extra.split(";") if x.strip()]


# ---------------------------------------------------------------- 阶段 a
def _env_int(name, default, lo=1, hi=12):
    """读整型环境变量并夹到安全区间（写错不崩、也不会把 prompt 撑爆）。"""
    try:
        return max(lo, min(hi, int(os.environ.get(name) or default)))
    except (TypeError, ValueError):
        return default


# 选表召回档位（2026-11-22 扩大召回）
# 背景：k=3/max_tables=4 时，「各个品牌分别卖出去多少钱」这类同义问法
# 会让 04_fact_order（金额所在表）BM25 只拿 0.76 分被截掉，
# 模型手里没有金额字段 → 只能 quantity*unit_price 硬凑。
# 扩大召回 + 分档降级（塞不下就退 compact 渲染）比"少给表"安全得多：
# 丢表会断 JOIN 链、让模型编列名（实测踩过 8843 事故）。
SEL_K = _env_int("NL2S_SELECT_K", 5, 1, 10)
SEL_MAX_TABLES = _env_int("NL2S_SELECT_MAX_TABLES", 6, 1, 12)


def run_select(question, catalog_dir, db, supplement=None, primary_override=None):
    """读 catalog + BM25 选表。返回 (detail, index)。

    supplement：RAG 表名，只补候选、不参与排序。生产链路不传（2026-11-24 已下线），
                仅 tests/eval_supplement_ab.py 等实验路径使用。
    primary_override：主表仲裁（primary_arbiter）判出的表名，只采纳候选里的名字。
    """
    index = selector.load_index(catalog_dir, db)
    if not index:
        return None, None
    glossary = selector.load_glossary(catalog_dir, db)   # 缺失时为空，降级纯 BM25
    relations = selector.load_relations(catalog_dir, db)
    detail = selector.select_tables_detail(question, index, glossary=glossary,
                                           relations=relations,
                                           k=SEL_K, max_tables=SEL_MAX_TABLES,
                                           supplement=supplement,
                                           primary_override=primary_override)
    return detail, index


# ---------------------------------------------------------------- 阶段 b
def run_prompt(question, catalog_dir, db, tables, glossary_hits, max_rows,
               join_hints=None):
    pairs = [(t, "") for t in tables]
    return prompt_builder.build_prompt(question, pairs, catalog_dir=catalog_dir,
                                       db=db, max_rows=max_rows,
                                       glossary_hits=glossary_hits,
                                       join_hints=join_hints or [])


# ---------------------------------------------------------------- LLM
def _clean_sql_reply(reply):
    s = guard.strip_fences(reply or "")
    # 去掉模型可能带的解释性前缀：取第一个 SELECT/WITH 起的部分
    low = s.lower()
    idx = min([i for i in (low.find("select"), low.find("with")) if i >= 0] or [-1])
    if idx > 0:
        s = s[idx:]
    # 多行压成一行
    s = " ".join(s.split())
    return s.strip()


def generate_sql(prompt, timeout_s=LLM_TIMEOUT_S):
    t0 = time.time()
    msgs = [{"role": "system", "content": SQL_SYSTEM},
            {"role": "user", "content": prompt}]
    reply = dbmod.call_llm(msgs, timeout=int(max(5, timeout_s)))
    sql = _clean_sql_reply(reply)
    return sql, int((time.time() - t0) * 1000)


def repair_sql(prompt, bad_sql, error_msg, timeout_s=LLM_TIMEOUT_S):
    """纠错回路（只跑一次）：原 SQL + 真实错误 + 同一份表结构。"""
    t0 = time.time()
    msgs = [{"role": "system", "content": SQL_SYSTEM},
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": bad_sql},
            {"role": "user",
             "content": ("上面这条 SQL 在 MySQL 8.0 执行时报错：\n%s\n\n"
                         "请只输出修正后的一条 SELECT 语句。"
                         "只能使用上面列出的表和字段，必须带 LIMIT。" % (error_msg or "")[:600])}]
    reply = dbmod.call_llm(msgs, timeout=int(max(5, timeout_s)))
    return _clean_sql_reply(reply), int((time.time() - t0) * 1000)


def replan_sql(prompt, bad_sql, verdict, timeout_s=LLM_TIMEOUT_S):
    """结果校验不通过时，带着判定结论**重新规划一次**（verify → re-plan）。

    与 `repair_sql` 的分工：
      repair_sql   SQL **跑不起来**（报错/列不存在）→ 改语法/改列名
      replan_sql   SQL **跑通了但结果不对**（0 行、维度没分组、结构错）→ 重新理解问题

    后者是原来缺的一条边：只有执行报错才重试，"跑通了但答错"直接交给用户。
    实测 130 条成功查询里 13 条返回 0 行（10%），全部报 ok。

    prompt 复用生成阶段的同一份表结构，不新增隐私面（同 `repair_sql` 的取舍）。
    """
    t0 = time.time()
    msgs = [{"role": "system", "content": SQL_SYSTEM},
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": bad_sql},
            {"role": "user",
             "content": ("上面这条 SQL 能正常执行，但结果被判定为**不可信**：\n%s\n\n"
                         "请重新理解用户问题，只输出一条新的 SELECT 语句。注意：\n"
                         "1. 如果过滤值在库里确实存在、结果却为空，多半是**关联层级没展开**"
                         "（例如分类表有 category_level/parent_id，父分类的商品挂在子分类下，"
                         "需要多 JOIN 一层 parent_id）；也可能是 JOIN 条件写错了。\n"
                         "2. **不要为了让结果非空而删掉过滤条件**——那会把\"查不到\"变成\"全表总数\"，"
                         "比空结果更糟。\n"
                         "3. 只能使用上面列出的表和字段，必须带 LIMIT。"
                         % (verdict or "")[:600])}]
    reply = dbmod.call_llm(msgs, timeout=int(max(5, timeout_s)))
    return _clean_sql_reply(reply), int((time.time() - t0) * 1000)


# ---------------------------------------------------------------- 主流程
def _run(params, ctx):
    ctx = ctx or {}
    t0 = time.time()
    # 2026-11-25 T0/T1 埋点：
    #   T0 = 提问 → 首个可用结果（指标快路径命中，或 SQL 首次跑出数）
    #   T1 = 提问 → 可信结果（四道检查 + verify 全过，含 replan）
    # 失败/不可信轮 t1_ms=None 并带 t1_reason，"没有值"必须显式。
    tc = {"t0_ms": None, "t1_ms": None, "t1_reason": ""}

    def _mark_t0():
        if tc["t0_ms"] is None:
            tc["t0_ms"] = (time.time() - t0) * 1000.0
    db = (params.get("db") or "").strip()
    question = (params.get("question") or "").strip()
    max_rows = params.get("max_rows") or DEFAULT_MAX_ROWS
    max_rows = max(1, min(int(max_rows), 100))
    catalog_dir = _catalog_dir(ctx)
    timeout_s = int((ctx.get("timeout_s") or 120))
    dry_run = bool(ctx.get("dry_run"))
    trace = {"stages": {}}

    def fail(code, message, hint):
        return _fail(code, message, hint, t0, **trace)

    if not db:
        return fail("BAD_PARAMS", "缺少 db 参数", "传入数据库名，例如 excel_import")
    if not question:
        return fail("BAD_PARAMS", "缺少 question 参数", "把用户原话原样传进来，不要改写")

    # ---- 阶段 0：指标快路径（确定性，不调 LLM）
    # 命中就按语义层的固定公式拼 SQL；没命中或维度越界就回退到 LLM 全链路。
    # 收益：口径 100% 可控、耗时从 ~15s 降到百毫秒级；代价是要维护 semantics 配置。
    tm = time.time()
    try:
        mres = metricmod.try_answer(question, db, max_rows=max_rows)
    except Exception as e:  # noqa: BLE001  指标层异常绝不能影响主链路
        mres = {"skip": "指标层异常：%s: %s" % (type(e).__name__, e)}
    if mres and mres.get("sql"):
        # 截断透明（审计 P0-4）：分组/明细结果不能悄悄只回 max_rows 行。
        # 这里按 max_rows+1 探测，多出来一行就说明被截断；db.execute 现在会
        # 主动多取一行并回报 truncation，不再依赖"取满 100 就猜是被截断"
        # 那种保守估计（那会让正好 100 行的真实结果被误标为截断）。
        # 无维度（聚合标量）固定只回 1 行，不需要探测。
        probe_rows = min(max_rows + 1, 1000) if mres.get("dims") else max_rows
        m_sql, m_err = guard.guard_sql(mres["sql"], probe_rows,
                                        allowed_dbs=_allowed_dbs(db))
        if not m_err:
            m_rows, m_cols, m_ex, m_trunc = _execute_ex(m_sql, db, probe_rows)
            if not m_ex:
                metric_ms = int((time.time() - tm) * 1000)
                trace["stages"]["metric_ms"] = metric_ms
                _mark_t0()          # 快路径出数即"首个可用结果"
                trace["metric"] = mres["metric"]
                # 两种截断来源合并：探测行本身多取到了一行，或执行层回传了截断。
                truncated = bool(m_trunc)
                if len(m_rows) > max_rows:
                    truncated = True
                    m_rows = m_rows[:max_rows]
                want_limit = mres.get("limit_requested")
                if want_limit and int(want_limit) > int(max_rows):
                    # 用户要「前N个」但被 max_rows 收紧：这也是截断
                    truncated = True
                data = {
                    "rows": m_rows,
                    "sql": m_sql,
                    "table_used": [mres.get("base") or ""],
                    "join_hints": [],
                    "columns": m_cols,
                    "row_count": len(m_rows),
                    "truncated": truncated,
                    "row_limit": int(max_rows),
                    "repairs": 0,
                    "prompt_chars": 0,
                    "select_ms": metric_ms,
                    "gen_ms": 0,
                    "fk_added": [],
                    "adapted_rule": None,
                    "path": "metric",
                    "metric": mres["metric"],
                    "metric_name": mres["name"],
                    # 粒度切换透明化：订单级指标按商品维度拆分时自动改用行级指标，
                    # 调用方要把 split_note 显示出来，否则用户不知道口径变了。
                    "metric_split_from": mres.get("split_from"),
                    "metric_split_note": mres.get("split_note"),
                    "metric_unit": mres.get("unit") or "",
                    "metric_dims": mres.get("dims") or [],
                    "metric_filters": mres.get("filters") or [],
                    "metric_time": mres.get("time"),
                }
                if truncated:
                    data["notice"] = ("结果已截断：只返回前 %d 行，实际结果可能更多"
                                      "（调大 max_rows 或缩小问题范围）" % max_rows)
                    _trace(ctx, "指标结果已截断：max_rows=%d" % max_rows)
                # 快路径口径写死、无 LLM，出数即可信：T0=T1=metric_ms。
                data["t0_ms"] = round(tc["t0_ms"] or metric_ms, 3)
                data["t1_ms"] = data["t0_ms"]
                data["t1_reason"] = ""
                trace["stages"]["t0_ms"] = data["t0_ms"]
                trace["stages"]["t1_ms"] = data["t1_ms"]
                return _ok(data, metric_ms, **trace)
            _trace(ctx, "指标 SQL 执行失败，回退 LLM：%s" % str(m_ex)[:150])
        else:
            _trace(ctx, "指标 SQL 未过安全校验，回退 LLM：%s" % m_err)
    elif mres and mres.get("skip"):
        trace["stages"]["metric_skip"] = mres["skip"]

    # ---- 阶段 a0：RAG 补表 —— 已于 2026-11-24 移除
    # 真正的缺口是交易动词不在 _ORDER_FACT_WORDS 里，04/05 在召回阶段就没进池；
    # 补上动词后开/关补表指标完全等价（85题 85/85 对 85/85、fresh 两批同），
    # 开着只多 2 张噪声、每题白花一次 SchemaStore 检索（≈3ms）。
    # 依据 docs/RAG补表-取舍评估-20261124.md；能力仍留在 selector(supplement=)。

    # ---- 阶段 a：选表（纯 Python）+ 主表仲裁（2026-11-24）
    # 两段式：先跑基线选表（2~3ms）；门控触发（主表是维表 + 计数问法/分差胶着）
    # 才花一次单跳 LLM 判主体，判出就带着 primary_override 重选一次。
    # 选表本身仍是纯 Python——LLM 只决定"谁是主表"，不参与打分/裁剪。
    # params.primary_override：上层已仲裁过时直接应用，跳过仲裁（省一次调用）。
    ta = time.time()
    forced_primary = str(params.get("primary_override") or "").strip()
    detail, index = run_select(question, catalog_dir, db)
    arb_info = None
    if index is not None and detail.get("tables"):
        if forced_primary:
            arb_info = {"fired": True, "gate": "forced", "primary": forced_primary}
            d2, i2 = run_select(question, catalog_dir, db,
                                primary_override=forced_primary)
        else:
            # cache_dir：评测隔离用（V1.1 切片 B）。评测传独立临时目录后，
            # 主表仲裁既不读生产缓存（0-LLM 捷径会虚高成绩）、也不把
            # 评测问题的仲裁结果写进生产缓存（反向污染）。生产路径传 None
            # 走默认 data/cache/primary_arbiter/，行为不变。
            arb_info = arbiter.arbitrate(
                question, db, catalog_dir, index, detail,
                cache_dir=(ctx or {}).get("arbiter_cache_dir"))
            if arb_info.get("primary"):
                d2, i2 = run_select(question, catalog_dir, db,
                                    primary_override=arb_info["primary"])
            else:
                d2 = None
        if d2 and d2.get("tables"):
            detail, index = d2, i2
    select_ms = int((time.time() - ta) * 1000)
    trace["stages"]["select_ms"] = select_ms
    if arb_info:
        trace["arbiter"] = {k: arb_info[k] for k in
                            ("fired", "gate", "primary", "pool", "ms", "cached",
                             "cache_saved", "reply", "error") if k in arb_info}

    if index is None:
        return fail("NO_SCHEMA_FOUND",
                    "catalog 里没有库 %s 的表索引" % db,
                    "先用 e2s 导入这个库，或检查 db 参数名")
    if not detail["tables"]:
        return fail("NO_SCHEMA_FOUND",
                    "问题「%s」在 %s 的表索引里检索不到相关表（最高分 %.2f）"
                    % (question[:40], db, detail.get("top_score", 0.0)),
                    "换成带业务名词的问法，例如「订单/商品/客户/退款」相关的说法")

    tables = detail["tables"]
    trace["tables"] = tables
    if select_ms > SELECT_BUDGET_MS:
        _trace(ctx, "警告：选表耗时 %dms 超出 %dms 预算" % (select_ms, SELECT_BUDGET_MS))

    # ---- 阶段 b0：FAQ+RAG 口径知识检索（v1.2.0 新增）
    # 知识源 = e2s schema prompt 抽离的 FAQ（data/faq/<db>/*.md，faq_import 生成草稿）。
    # 复合两层：FAQ 精确（变体子串命中，<1ms）+ RAG 语义（本地 bge-m3，不可用降级
    # 纯关键词，绝不阻塞主链路）。命中转 glossary_hits 格式走现有注入通道，
    # 与 selector 术语按 term 去重（glossary 优先，FAQ 纯增量）。
    tf = time.time()
    glossary_hits = list(detail.get("glossary") or [])
    faq_info = {"layer": "off", "hits": [], "ms": 0, "detail": []}
    if faqmod.enabled():
        try:
            faq_info = faqmod.lookup(
                question, db,
                exclude_terms=[str(h.get("term") or "") for h in glossary_hits])
            if faq_info.get("hits"):
                glossary_hits = glossary_hits + faq_info["hits"]
        except Exception as e:  # noqa: BLE001  FAQ 层异常绝不影响主链路
            faq_info = {"layer": "error", "hits": [], "ms": int((time.time() - tf) * 1000),
                        "detail": [], "error": str(e)[:120]}
    faq_ms = int((time.time() - tf) * 1000)
    trace["stages"]["faq_ms"] = faq_ms
    if faq_info.get("layer") not in ("empty", "disabled", "none", "off"):
        trace["faq"] = {"layer": faq_info.get("layer"),
                        "hits": len(faq_info.get("hits") or []),
                        "ms": faq_info.get("ms"),
                        "terms": [h.get("term") for h in (faq_info.get("hits") or [])]}

    # ---- 阶段 b0b：schema 知识预取（红线/口径，v1.4.0）
    # 知识源 = e2s 写入 schema_chunk 的表结构/口径/红线块。
    # 通过 pluginlib.schema_store 的公开接口读取，不再 import kb 插件的
    # 私有 KBStore（插件之间只共享 pluginlib，不互相读内部模块）。
    # 命中转 glossary_hits 走与 FAQ 相同的注入通道；预算受限，绝不挤压表结构。
    # 任何异常都降级——知识层不能阻塞主链路。
    ts = time.time()
    srag_info = {"layer": "off", "hits": [], "ms": 0}
    if schemarag_enabled():
        try:
            from pluginlib.schema_store import SchemaStore
            store = SchemaStore()
            try:
                srag_hits = store.glossary_hits(
                    db, question, k=2,
                    budget_chars=srag_budget(),
                    exclude_terms=[str(h.get("term") or "")
                                   for h in glossary_hits])
            finally:
                store.close()
            if srag_hits:
                glossary_hits = glossary_hits + srag_hits
                srag_info = {"layer": "hit", "hits": len(srag_hits),
                             "ms": int((time.time() - ts) * 1000),
                             "terms": [h.get("term") for h in srag_hits]}
        except Exception as e:  # noqa: BLE001  RAG 层异常绝不影响主链路
            srag_info = {"layer": "error", "hits": 0,
                         "ms": int((time.time() - ts) * 1000),
                         "error": str(e)[:120]}
    trace["stages"]["schema_rag_ms"] = srag_info["ms"]
    if srag_info.get("layer") != "off":
        trace["schema_rag"] = srag_info

    # ---- 阶段 b：拼 prompt（含选中的表 + 固定红线）
    tb = time.time()
    prompt, pmeta = run_prompt(question, catalog_dir, db, tables,
                               glossary_hits, max_rows,
                               join_hints=detail.get("join_hints"))
    # 业务红线**固定注入**（2026-11-22）：不再依赖 glossary 检索命中。
    # 实测「各品牌的销售额」能检索到红线，「各个品牌卖出去多少钱」一个词都
    # 匹配不上 → 红线丢失 → 模型用 quantity*unit_price 硬凑。
    # 红线是硬约束，必须每次都带；插在表结构之前，避免被长表格淹没。
    try:
        prompt, rl_meta = redlines.inject(prompt, db, catalog_dir=catalog_dir,
                                          tables=tables)
        trace["redlines"] = rl_meta
        if rl_meta.get("chars"):
            trace["stages"]["redlines"] = "%d 字/状态组%d" % (
                rl_meta["chars"], rl_meta.get("status_groups") or 0)
    except Exception as e:  # noqa: BLE001  红线注入失败绝不能拖垮主链路
        trace["stages"]["redlines_error"] = "%s: %s" % (type(e).__name__,
                                                        str(e)[:100])
    pmeta = dict(pmeta, prompt_chars=len(prompt))
    prompt_ms = int((time.time() - tb) * 1000)
    trace["stages"]["prompt_ms"] = prompt_ms
    trace["prompt_chars"] = pmeta["prompt_chars"]

    # ---- 阶段 c/0：模型是否可用
    if not dbmod.llm_available():
        return fail("INTERNAL", "未配置 LLM_API_KEY，无法生成 SQL",
                    "在 excel2mysql/.env 里配置 LLM_API_KEY 后重试")

    # ---- 生成 SQL
    try:
        sql, gen_ms = generate_sql(prompt, min(LLM_TIMEOUT_S, timeout_s))
    except Exception as e:  # noqa: BLE001
        # 熔断开启时 core._call_llm 会秒抛（不再等满 60s 超时，审计 C7），
        # 这时给调用方一个明确的「服务不可用」码，而不是笼统的 INTERNAL——
        # 上层的失败处置（hop2）没 LLM 可用，需要靠这个码走纯规则分支。
        if "熔断" in str(e):
            return fail("LLM_UNAVAILABLE", "AI 服务熔断保护中：%s" % str(e)[:120],
                        "稍等几十秒重试；指标速查（「本月销售额」等）不受影响")
        return fail("INTERNAL", "调用 LLM 失败：%s: %s" % (type(e).__name__, e),
                    "检查网络或 LLM_API_BASE 是否可达")
    trace["stages"]["gen_ms"] = gen_ms

    # 预算在执行**前**就检查：两次 LLM 各 60s，最坏 120s+，
    # 以前的检查放在执行后，等于没约束（审计 P2）。
    if _deadline_reached(t0, timeout_s):
        return _fail("TIMEOUT", "生成 SQL 已用尽 %ds 预算" % timeout_s,
                     "缩小问题范围，或调高 ctx.timeout_s", t0,
                     sql=(sql or "")[:500], **trace)

    if _is_no_sql(sql):
        return fail("NO_SCHEMA_FOUND",
                    "模型判断问题与 %s 的表无关，未生成 SQL" % db,
                    "确认问题是否在问这个库的数据；问别的事就别用 nl2s")

    # ---- 阶段 c-0：问题↔SQL 对齐审查 + 向量知识重取（2026-11-21 新增）
    # 解决"SQL 能跑、结果非空，但没回答用户问题"的静默错误：
    # 规则预检（零成本）→ 可疑才 LLM 审稿 → 不过关按关键词回 schema_chunk
    # 向量库重取表结构/口径/红线 → 拼回 prompt 重生成一次（有预算上限）。
    try:
        schema_hint = {}
        for t in (tables or [])[:6]:
            cols = []
            try:
                cols = colmod.table_columns(catalog_dir, db, t) or []
            except Exception:  # noqa: BLE001
                cols = []
            schema_hint[t] = list(cols)[:14]
        remain = max(8, int(timeout_s - (time.time() - t0)))

        def _review_chat(msgs):
            return dbmod.call_llm(msgs, timeout=min(40, max(8, remain)))

        def _regen(prompt2):
            return generate_sql(prompt2, min(LLM_TIMEOUT_S, max(8, remain)))

        sql, rv = sql_review.review_loop(
            question, sql, db, prompt,
            generate_fn=_regen, chat_fn=_review_chat,
            schema_hint=schema_hint,
            should_stop=lambda: (_deadline_reached(t0, timeout_s)
                                 or timeout_s - (time.time() - t0) < 10))
        trace["sql_review"] = {k: rv.get(k) for k in
                               ("mode", "reviewed", "retried", "rag_chunks",
                                "cheap_problems", "problems", "keywords",
                                "notes") if rv.get(k) not in (None, [], "")}
        if rv.get("reviewed"):
            trace["stages"]["sql_review"] = ("审稿 %s / 重生成 %d / 知识块 %d"
                                             % ("不过关" if rv.get("problems") else "通过",
                                                rv.get("retried") or 0,
                                                rv.get("rag_chunks") or 0))
        if _is_no_sql(sql):
            return fail("NO_SCHEMA_FOUND",
                        "模型判断问题与 %s 的表无关，未生成 SQL" % db,
                        "确认问题是否在问这个库的数据；问别的事就别用 nl2s")
    except Exception as e:  # noqa: BLE001  反思层故障不影响主链路
        trace["stages"]["sql_review_error"] = "%s: %s" % (type(e).__name__, str(e)[:120])

    # ---- 阶段 c：安全校验
    # 「最高的商品」这类极值问题收紧到 1 行：模型常写 LIMIT 100，等于没回答
    sql = guard.tighten_superlative(question, sql)
    # 截断探测：guard 补的 LIMIT 要到 max_rows+1，执行层才有多出的那一行可看。
    # 否则 LIMIT 正好卡在 max_rows，永远无法区分"刚好 N 行"和"被砍到 N 行"。
    probe_rows = int(max_rows) + 1
    gsql, err = guard.guard_sql(sql, probe_rows,
                                allowed_dbs=_allowed_dbs(db))
    if err:
        trace["stages"]["guard"] = err
        return _fail("SQL_UNSAFE",
                     "生成的 SQL 未通过安全校验（非单条 SELECT 或含危险关键字）",
                     "重试一次；若反复出现，说明 catalog 缺少对应字段说明",
                     t0, rejected_sql=sql[:500], **trace)

    # ---- 执行前的表名预校验：模型会凭空写出 "04_fact_order_item"（真实表是 05_...）
    #      这类错只有 MySQL 报 1146，报错信息里没有正确表名，纠错基本救不回来。
    #      必须先于列名校验：表都不存在时，逐列核对没有意义，还会刷一堆噪音。
    tab_problems, tab_detail = colmod.check_tables(gsql, catalog_dir, db)
    if tab_problems:
        trace["stages"]["table_check"] = tab_detail[:200]

    # ---- 执行前的列名预校验：把「哪张表有哪列」喂给纠错，比 MySQL 原生 1054 更有用
    if tab_problems:
        col_problems, col_detail = tab_problems, tab_detail
    else:
        col_problems, col_detail = colmod.check_columns(gsql, catalog_dir, db, tables)
    if col_problems:
        trace["stages"]["column_check"] = col_detail[:200]

    # ---- JOIN 条件校验：编造的 JOIN 会执行成功但返回 0 行（静默错误）
    #      实测：oi.order_id = c.customer_id 能跑通，但结果永远是空的。
    if not col_problems:
        join_problems, join_detail = colmod.check_joins(
            gsql, catalog_dir, db, tables, detail.get("join_hints"))
        if join_problems:
            col_problems = join_problems
            col_detail = join_detail
            trace["stages"]["join_check"] = join_detail[:200]

    # ---- 阶段 d：执行 + 最多 1 次纠错
    rows_truncated = False      # 执行层回报的真实截断信号（供最终判定用）
    if col_problems:
        # 提示语要说清是表错还是列错：纠错模型看到"列名不存在"却要改表名，
        # 会以为只需换列，改不到点上。
        reason = "表名不存在：" if tab_problems else "列名不存在："
        rows, cols, exec_error = [], [], reason + col_detail
    else:
        rows, cols, exec_error, rows_truncated = _execute_ex(gsql, db, max_rows)
        if not exec_error:
            _mark_t0()      # SQL 跑出数 = 首个可用结果
    repairs = 0
    if exec_error and not dry_run and not _deadline_reached(t0, timeout_s):
        repairs = 1
        trace["stages"]["repair"] = 1
        remain = max(5, int(timeout_s - (time.time() - t0)))
        try:
            sql2, rep_ms = repair_sql(prompt, gsql, exec_error,
                                      min(LLM_TIMEOUT_S, remain))
            trace["stages"]["repair_ms"] = rep_ms
        except Exception as e:  # noqa: BLE001
            trace["stages"]["repair_error"] = "%s: %s" % (type(e).__name__, e)
            sql2 = ""
        if sql2 and not _is_no_sql(sql2):
            sql2 = guard.tighten_superlative(question, sql2)
            gsql2, err2 = guard.guard_sql(sql2, probe_rows,
                                          allowed_dbs=_allowed_dbs(db))
            if not err2:
                rows2, cols2, exec_error2, trunc2 = _execute_ex(gsql2, db, max_rows)
                if not exec_error2:
                    gsql, rows, cols, exec_error = gsql2, rows2, cols2, None
                    rows_truncated = trunc2
                else:
                    exec_error = exec_error2
            else:
                exec_error = "纠错后的 SQL 仍未通过安全校验：%s" % err2
        elif not exec_error:
            pass

    # ---- 空结果修复 + 可疑全表总数质询（Dify V3 实体探测 × WrenAI 值画像，收窄版）
    # 两个触发面（0~1 次 LLM，绝不做开放循环）：
    #   a) SQL 合法但 0 行：确定性值画像匹配（catalog 取值 + DISTINCT 实查），
    #      唯一命中直接改写字面量；匹配不出才给 LLM 重写一次（重新过 guard）。
    #   b) SQL 里没有任何实体过滤条件、但问题剥掉指标词后还有实体词
    #      （empty_repair.suspicious_total）→ 疑似"取值列找不到就丢条件"返回
    #      全表总数冒充实体的数据 → LLM 质询：补条件 / NO_SQL / 确认全局统计。
    # 不做开放 ReAct 循环——见 empty_repair.py 模块注释与 ARCHITECTURE-REVIEW 3.4。
    empty_action = None
    _suspect = (not exec_error and not dry_run
                and empty_repair.suspicious_total(gsql, question, db))
    if ((not exec_error and not rows) or _suspect) \
            and repairs == 0 and not _deadline_reached(t0, timeout_s):
        mode = "coverage" if rows else "empty"   # rows 非空必然是 _suspect 触发
        try:
            er = empty_repair.attempt(question, gsql, prompt, catalog_dir, db,
                                      tables, t0, timeout_s, mode=mode)
        except Exception as e:  # noqa: BLE001  修复回路异常绝不影响主链路
            er = {"action": "error",
                  "note": "空结果修复异常跳过：%s: %s" % (type(e).__name__, str(e)[:80])}
        empty_action = er.get("action")
        trace["stages"]["empty_repair"] = er.get("note") or empty_action
        if empty_action == "no_such_entity":
            rows, cols = [], []          # 诚实返回"没有"，不保留全表总数
        elif er.get("sql"):
            # 改写后的 SQL 必须重新过 guard（2026-11-23 审查 P0-2）：
            # empty_repair 返回的是 LLM 产物（rewritten_llm）或对原 SQL 的
            # 字面量替换（rewritten_deterministic），没有这一步就会绕过
            # allowed_dbs（能读别的库）和 LIMIT 收紧。docstring 里
            # "sql 待 plugin 重新 guard" 说的就是这里，此前一直没做。
            gsql2, gerr2 = guard.guard_sql(er["sql"], probe_rows,
                                           allowed_dbs=_allowed_dbs(db))
            if gerr2:
                trace["stages"]["empty_repair_rewrite_rejected"] = (
                    "guard: %s" % gerr2)
                _trace(ctx, "空结果修复的改写未过安全校验，丢弃：%s" % gerr2)
                if mode == "coverage":
                    rows, cols = [], []  # 质询失败不保留可疑的全表总数
            else:
                rows2, cols2, ex2, trunc2 = _execute_ex(gsql2, db, max_rows)
                if not ex2:
                    gsql, rows, cols = gsql2, rows2, cols2
                    rows_truncated = trunc2
                elif mode == "coverage":
                    rows, cols = [], []  # 质询后的改写失败也不保留错误总数
                    trace["stages"]["empty_repair_rewrite_failed"] = str(ex2)[:150]
                else:
                    trace["stages"]["empty_repair_rewrite_failed"] = str(ex2)[:150]

    if exec_error:
        return _fail("SQL_FAILED",
                     "SQL 执行失败（已自动纠正 1 次仍失败）：%s" % exec_error[:400],
                     "换个问法，或先确认 e2s 导入的表与 catalog 一致",
                     t0, sql=gsql[:500], repairs=repairs, **trace)

    if _deadline_reached(t0, timeout_s):
        return _fail("TIMEOUT", "总耗时超过 %ds" % timeout_s,
                     "缩小问题范围或调高 ctx.timeout_s", t0, **trace)

    # 截断透明（审计 P0-4）：guard 按 max_rows+1 补 LIMIT，执行层再多取一行，
    # 所以这里拿到的是**真实信号**，而不是"取满 max_rows 就猜被截断"。
    # 旧写法会把"正好 100 行的完整结果"错标成截断，同样误导用户。
    # 保底：执行层没回报时，退回旧的保守判断（宁可多提示，不可漏提示）。
    llm_truncated = bool(rows_truncated or
                         (len(rows) >= int(max_rows) and len(rows) > int(max_rows)))
    # ---- 结果校验（reflect/verify 的确定性部分，0 LLM）
    # 放在 empty_repair 之后：修完还是空、或者形状/维度不对，都在这里定性。
    # 直接回答"结果可不可信、不可信属于哪一类"，不再让 empty_repair 猜。
    try:
        _sem = metricmod.load(db)
    except Exception:                      # noqa: BLE001  语义层缺失不影响校验
        _sem = None
    vres = verifymod.check(question, gsql, rows, cols, db=db, sem=_sem,
                           max_rows=max_rows)

    # ---- 反射控制器：收齐信号，统一决定下一步（原来这里是硬编码的 if）
    #
    # 信号可信度排序：verify（实查过取值）> exec（真跑了）> sql_review（正则猜）
    # > empty_repair（推理得出的断言）。后者只能当参考——它的推理
    #「取值存在 + 结果为空 = 没数据」跳过了一种可能（结构/JOIN 错），
    # 实测把「家用电器有哪些」的层级问题判成了"真没数据"。
    rp = {"action": reflectmod.ACCEPT, "reason": ""}
    try:
        rp = reflectmod.plan({
            "verify": vres,
            "empty": {"action": empty_action or ""},
            "exec": {"error": exec_error or "", "rows": len(rows or [])},
            "static": {"problems": (locals().get("rv") or {}).get("problems") or []},
            "attempts": {"regenerated": repairs},
        })
    except Exception as e:                 # noqa: BLE001  仲裁异常不能拖垮主链路
        trace["stages"]["reflect_error"] = "%s: %s" % (type(e).__name__, e)
    trace["reflect"] = {k: v for k, v in rp.items() if v}
    if rp.get("conflict"):
        trace["stages"]["reflect_conflict"] = rp["conflict"]

    if (rp.get("action") == reflectmod.REGENERATE and not dry_run
            and not _deadline_reached(t0, timeout_s)):
        remain = max(5, int(timeout_s - (time.time() - t0)))
        sql3 = ""
        try:
            # 提示用 reflect 挑出来的那条（block 级、最可信），不再整段 summary 塞进去
            sql3, rp_ms = replan_sql(prompt, gsql, rp.get("hint") or vres.get("summary"),
                                     min(LLM_TIMEOUT_S, remain))
            trace["stages"]["replan_ms"] = rp_ms
        except Exception as e:             # noqa: BLE001  重规划失败不影响已有结果
            trace["stages"]["replan_error"] = "%s: %s" % (type(e).__name__, e)
        if sql3 and not _is_no_sql(sql3) and sql3.strip() != (gsql or "").strip():
            sql3 = guard.tighten_superlative(question, sql3)
            gsql3, gerr3 = guard.guard_sql(sql3, probe_rows,
                                           allowed_dbs=_allowed_dbs(db))
            if gerr3:
                trace["stages"]["replan_rejected"] = "guard: %s" % gerr3
            else:
                r3, c3, e3, t3 = _execute_ex(gsql3, db, max_rows)
                if e3:
                    trace["stages"]["replan_exec_error"] = str(e3)[:160]
                else:
                    gsql, rows, cols = gsql3, r3, c3
                    rows_truncated = t3
                    repairs = 1
                    trace["stages"]["replan"] = 1
                    # 重规划救回了数据：empty_repair 那个结论已经过时，
                    # 留着 genuine_empty 会让下游（前端/审计/评测）以为"真没数据"。
                    if rows and (empty_action or "") == "genuine_empty":
                        empty_action = "replan_fixed"
                    # 二次判定：这一步才是"看结果再判断"的闭环
                    vres = verifymod.check(question, gsql, rows, cols, db=db,
                                           sem=_sem, max_rows=max_rows)
                    llm_truncated = bool(rows_truncated)
    data = {
        "rows": rows,
        "sql": gsql,
        "table_used": tables,
        "join_hints": detail.get("join_hints", []),
        "columns": cols,
        "row_count": len(rows),
        "truncated": llm_truncated,
        "row_limit": int(max_rows),
        "repairs": repairs,
        "empty_repair": empty_action or "",
        # verify：issues 是给前端/调试的明细；verify_summary 是给总结模型
        # 和用户的一句话结论（人话，不含 code）。
        "verify": vres,
        "verify_summary": vres.get("summary") or "",
        "prompt_chars": pmeta["prompt_chars"],
        "select_ms": select_ms,
        "gen_ms": trace["stages"].get("gen_ms", 0),
        "fk_added": detail.get("fk_added", []),
        "adapted_rule": _glossary_hint(detail),
        "faq_layer": faq_info.get("layer") or "",
        "faq_terms": [h.get("term") for h in (faq_info.get("hits") or [])],
    }
    if llm_truncated:
        data["notice"] = ("结果已截断：只返回前 %d 行，实际结果可能更多"
                          "（调大 max_rows 或缩小问题范围）" % max_rows)
    # ---- T1：可信结果（四道检查 + verify 全过，含 replan 重试）
    _mark_t0()                     # 兜底：万一前面没打上，至少 T0 有值
    if exec_error or rows is None:
        tc["t1_reason"] = "exec_error"
    elif (vres or {}).get("blocked"):
        tc["t1_reason"] = "verify_blocked"
    else:
        tc["t1_ms"] = (time.time() - t0) * 1000.0
    data["t0_ms"] = round(tc["t0_ms"] or 0.0, 3)
    data["t1_ms"] = None if tc["t1_ms"] is None else round(tc["t1_ms"], 3)
    data["t1_reason"] = tc["t1_reason"]
    trace["stages"]["t0_ms"] = data["t0_ms"]
    trace["stages"]["t1_ms"] = data["t1_ms"]
    elapsed = int((time.time() - t0) * 1000)
    return _ok(data, elapsed, **trace)


def _glossary_hint(detail):
    gl = detail.get("glossary") or []
    return gl[0] if gl else None


def _is_no_sql(sql):
    s = (sql or "").strip().upper()
    return s.startswith("NO_SQL") or s.startswith("NO SQL") or s == "NONE"


def _execute_safe(sql, db, max_rows):
    """执行，把 DB 异常翻译成错误字符串（不抛）。返回 (rows, cols, err)。"""
    rows, cols, err, _trunc = _execute_ex(sql, db, max_rows)
    return rows, cols, err


def _execute_ex(sql, db, max_rows):
    """同 _execute_safe，但额外回传"是否被截断"。返回 (rows, cols, err, truncated)。

    为什么要单独一个：界面必须能说清"你看到的 100 行不是全部"。
    以前 db.execute 硬顶 100 行且不回报，明细题被腰斩用户完全无感。
    """
    try:
        trunc = {}
        rows, cols, _ = dbmod.execute(sql, db, max_rows, truncation=trunc)
        return rows, cols, None, bool(trunc.get("truncated"))
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        for marker in ("Unknown column", "Unknown table", "doesn't exist",
                       "syntax", "Syntax error"):
            if marker in msg:
                return [], [], msg, False
        return [], [], msg, False


def _ok(data, elapsed_ms, **meta):
    m = {"elapsed_ms": elapsed_ms, "plugin": PLUGIN, "version": VERSION}
    m.update(meta)
    return {"ok": True, "data": data, "meta": m}


def _fail(code, message, hint, t0, **meta):
    """失败信封。**错误码保真**（与 pluginlib.envelope.fail 语义一致）：

    未登记的码（如上层靠它走降级分支的 LLM_UNAVAILABLE）不能被静默改写成
    INTERNAL——错误码是接口契约的一部分，无声替换会让调用方看不到真实原因。
    内置说明里没有的码，hint 兜底成"未登记的错误码（CODE）"。
    """
    elapsed = int((time.time() - t0) * 1000)
    m = {"elapsed_ms": elapsed, "plugin": PLUGIN, "version": VERSION}
    m.update(meta)
    code = str(code or "INTERNAL")
    default_hint = ERRORS.get(code)
    if default_hint is None:
        default_hint = "未登记的错误码（%s）" % code
    return {"ok": False,
            "error": {"code": code,
                      "message": str(message),
                      "hint": hint or default_hint},
            "meta": m}


# 契约入口：pluginlib.guarded 保证参数校验 + 绝不抛异常 + 信封兜底
run = guarded(MANIFEST, _run)
