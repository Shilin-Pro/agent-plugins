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
from . import guard, prompt_builder, selector
from . import db as dbmod
from . import metrics as metricmod
from .compat import guarded, MANIFEST, ERRORS

PLUGIN = "nl2s"
VERSION = "1.0.0"

DEFAULT_MAX_ROWS = 100
SELECT_BUDGET_MS = 200       # 选表预算
LLM_TIMEOUT_S = 60           # 单次 SQL 生成超时
MAX_REPAIR = 1               # 纠错重试最多 1 次

SQL_SYSTEM = ("你是严谨的 MySQL 分析师。只输出一条可执行的 SELECT 语句，"
              "不解释、不寒暄、不使用 markdown 代码块。")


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


# ---------------------------------------------------------------- 阶段 a
def run_select(question, catalog_dir, db):
    """读 catalog + BM25 选表。返回 (detail, index)。"""
    index = selector.load_index(catalog_dir, db)
    if not index:
        return None, None
    glossary = selector.load_glossary(catalog_dir, db)   # 缺失时为空，降级纯 BM25
    relations = selector.load_relations(catalog_dir, db)
    detail = selector.select_tables_detail(question, index, glossary=glossary,
                                           relations=relations, k=3, max_tables=4)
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


# ---------------------------------------------------------------- 主流程
def _run(params, ctx):
    ctx = ctx or {}
    t0 = time.time()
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
        m_sql, m_err = guard.guard_sql(mres["sql"], max_rows)
        if not m_err:
            m_rows, m_cols, m_ex = _execute_safe(m_sql, db, max_rows)
            if not m_ex:
                metric_ms = int((time.time() - tm) * 1000)
                trace["stages"]["metric_ms"] = metric_ms
                trace["metric"] = mres["metric"]
                return _ok({
                    "rows": m_rows,
                    "sql": m_sql,
                    "table_used": [mres.get("base") or ""],
                    "join_hints": [],
                    "columns": m_cols,
                    "row_count": len(m_rows),
                    "repairs": 0,
                    "prompt_chars": 0,
                    "select_ms": metric_ms,
                    "gen_ms": 0,
                    "fk_added": [],
                    "adapted_rule": None,
                    "path": "metric",
                    "metric": mres["metric"],
                    "metric_name": mres["name"],
                    "metric_unit": mres.get("unit") or "",
                    "metric_dims": mres.get("dims") or [],
                    "metric_filters": mres.get("filters") or [],
                    "metric_time": mres.get("time"),
                }, metric_ms, **trace)
            _trace(ctx, "指标 SQL 执行失败，回退 LLM：%s" % str(m_ex)[:150])
        else:
            _trace(ctx, "指标 SQL 未过安全校验，回退 LLM：%s" % m_err)
    elif mres and mres.get("skip"):
        trace["stages"]["metric_skip"] = mres["skip"]

    # ---- 阶段 a：选表（纯 Python，不调 LLM）
    ta = time.time()
    detail, index = run_select(question, catalog_dir, db)
    select_ms = int((time.time() - ta) * 1000)
    trace["stages"]["select_ms"] = select_ms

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

    # ---- 阶段 b：拼 prompt（只含选中的 1~3 张表）
    tb = time.time()
    prompt, pmeta = run_prompt(question, catalog_dir, db, tables,
                               detail["glossary"], max_rows,
                               join_hints=detail.get("join_hints"))
    prompt_ms = int((time.time() - tb) * 1000)
    trace["stages"]["prompt_ms"] = prompt_ms
    trace["prompt_chars"] = pmeta["prompt_chars"]

    # ---- 阶段 c/0：模型是否可用
    if not dbmod.llm_available():
        return fail("INTERNAL", "未配置 LLM_API_KEY，无法生成 SQL",
                    "在 excel2mysql\.env 里配置 LLM_API_KEY 后重试")

    # ---- 生成 SQL
    try:
        sql, gen_ms = generate_sql(prompt, min(LLM_TIMEOUT_S, timeout_s))
    except Exception as e:  # noqa: BLE001
        return fail("INTERNAL", "调用 LLM 失败：%s: %s" % (type(e).__name__, e),
                    "检查网络或 LLM_API_BASE 是否可达")
    trace["stages"]["gen_ms"] = gen_ms

    if _is_no_sql(sql):
        return fail("NO_SCHEMA_FOUND",
                    "模型判断问题与 %s 的表无关，未生成 SQL" % db,
                    "确认问题是否在问这个库的数据；问别的事就别用 nl2s")

    # ---- 阶段 c：安全校验
    # 「最高的商品」这类极值问题收紧到 1 行：模型常写 LIMIT 100，等于没回答
    sql = guard.tighten_superlative(question, sql)
    gsql, err = guard.guard_sql(sql, max_rows)
    if err:
        trace["stages"]["guard"] = err
        return _fail("SQL_UNSAFE",
                     "生成的 SQL 未通过安全校验（非单条 SELECT 或含危险关键字）",
                     "重试一次；若反复出现，说明 catalog 缺少对应字段说明",
                     t0, rejected_sql=sql[:500], **trace)

    # ---- 执行前的列名预校验：把「哪张表有哪列」喂给纠错，比 MySQL 原生 1054 更有用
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
    if col_problems:
        rows, cols, exec_error = [], [], "列名不存在：" + col_detail
    else:
        rows, cols, exec_error = _execute_safe(gsql, db, max_rows)
    repairs = 0
    if exec_error and not dry_run:
        repairs = 1
        trace["stages"]["repair"] = 1
        try:
            sql2, rep_ms = repair_sql(prompt, gsql, exec_error,
                                      min(LLM_TIMEOUT_S, max(5, timeout_s)))
            trace["stages"]["repair_ms"] = rep_ms
        except Exception as e:  # noqa: BLE001
            trace["stages"]["repair_error"] = "%s: %s" % (type(e).__name__, e)
            sql2 = ""
        if sql2 and not _is_no_sql(sql2):
            sql2 = guard.tighten_superlative(question, sql2)
            gsql2, err2 = guard.guard_sql(sql2, max_rows)
            if not err2:
                rows2, cols2, exec_error2 = _execute_safe(gsql2, db, max_rows)
                if not exec_error2:
                    gsql, rows, cols, exec_error = gsql2, rows2, cols2, None
                else:
                    exec_error = exec_error2
            else:
                exec_error = "纠错后的 SQL 仍未通过安全校验：%s" % err2
        elif not exec_error:
            pass

    if exec_error:
        return _fail("SQL_FAILED",
                     "SQL 执行失败（已自动纠正 1 次仍失败）：%s" % exec_error[:400],
                     "换个问法，或先确认 e2s 导入的表与 catalog 一致",
                     t0, sql=gsql[:500], repairs=repairs, **trace)

    if _deadline_reached(t0, timeout_s):
        return _fail("TIMEOUT", "总耗时超过 %ds" % timeout_s,
                     "缩小问题范围或调高 ctx.timeout_s", t0, **trace)

    data = {
        "rows": rows,
        "sql": gsql,
        "table_used": tables,
        "join_hints": detail.get("join_hints", []),
        "columns": cols,
        "row_count": len(rows),
        "repairs": repairs,
        "prompt_chars": pmeta["prompt_chars"],
        "select_ms": select_ms,
        "gen_ms": trace["stages"].get("gen_ms", 0),
        "fk_added": detail.get("fk_added", []),
        "adapted_rule": _glossary_hint(detail),
    }
    elapsed = int((time.time() - t0) * 1000)
    return _ok(data, elapsed, **trace)


def _glossary_hint(detail):
    gl = detail.get("glossary") or []
    return gl[0] if gl else None


def _is_no_sql(sql):
    s = (sql or "").strip().upper()
    return s.startswith("NO_SQL") or s.startswith("NO SQL") or s == "NONE"


def _execute_safe(sql, db, max_rows):
    """执行，把 DB 异常翻译成错误字符串（不抛）。"""
    try:
        rows, cols, _ = dbmod.execute(sql, db, max_rows)
        return rows, cols, None
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        for marker in ("Unknown column", "Unknown table", "doesn't exist",
                       "syntax", "Syntax error"):
            if marker in msg:
                return [], [], msg
        return [], [], msg


def _ok(data, elapsed_ms, **meta):
    m = {"elapsed_ms": elapsed_ms, "plugin": PLUGIN, "version": VERSION}
    m.update(meta)
    return {"ok": True, "data": data, "meta": m}


def _fail(code, message, hint, t0, **meta):
    elapsed = int((time.time() - t0) * 1000)
    m = {"elapsed_ms": elapsed, "plugin": PLUGIN, "version": VERSION}
    m.update(meta)
    return {"ok": False,
            "error": {"code": code if code in ERRORS else "INTERNAL",
                      "message": str(message),
                      "hint": hint or ERRORS.get(code, "")},
            "meta": m}


# 契约入口：pluginlib.guarded 保证参数校验 + 绝不抛异常 + 信封兜底
run = guarded(MANIFEST, _run)
