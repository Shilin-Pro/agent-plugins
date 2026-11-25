# -*- coding: utf-8 -*-
"""指标快路径「静默给错数字」回归（对应 results/audit/20261121/03-nl2s-semantics.md §4）。

盯六类缺陷，全部确定性、不调 LLM、不写真实库（只读 SELECT + 临时配置文件）：
  1. 时间表达：最近N天/周/月/年、近N个?月、YYYY年、YYYY-MM、M月；
     只要句子里有解析不了的时间语义（上季度/过去半年/本财年…）必须 skip，禁止全时段冒充区间；
  2. 同维度多值 -> IN，不能 AND 成恒假；与指标自身口径冲突 -> skip，不能返回 0.0；
  3. 中文单字实体（高优先级 -> high）不能被维度叫法"覆盖"掉后无过滤返回全库；
  4. max_rows 截断必须透出 data.truncated/notice；
  5. semantics_lint 要能拦住 joins 表不存在 / 别名拼错 / 状态占位符拼错；
  6. plugin._fail 不得把未登记错误码（LLM_UNAVAILABLE 等）静默改写 INTERNAL。
  7. columns 列名校验要能发现"选中表之外的真表 + 假列"。

跑法（秒级，需要本地 MySQL 只读连接；不调 LLM）：
    python -m plugins.nl2s.tests.test_metric_safety
"""
import copy
import datetime
import json
import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

# 离线化：不读 FAQ 文件、不连本地向量服务（本套件只测指标/配置/校验的确定性逻辑）
os.environ["NL2S_FAQ"] = "0"
os.environ["NL2S_FAQ_RAG"] = "0"

from plugins.nl2s import columns as colmod            # noqa: E402
from plugins.nl2s import db as dbmod                 # noqa: E402
from plugins.nl2s import guard, metrics, plugin      # noqa: E402
from plugins.nl2s import semantics_lint              # noqa: E402
from orchestrator import render as rendermod         # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
CATALOG = os.path.join(ROOT, "data", "catalog")
SEMANTICS = os.path.join(ROOT, "data", "semantics")
DB = "excel_import"
DB2 = "demo_aftersale"
# 固定锚点，避免依赖「今天」和库内 MAX() 的实际值：
# excel_import 数据截止 2026-06-01；demo_aftersale 截止 2026-03-06。
ANCHOR = datetime.datetime(2026, 6, 1, 10, 0, 0)
ANCHOR2 = datetime.datetime(2026, 3, 6, 17, 10, 0)
PAID = "o.is_deleted=0 AND o.order_status IN ('completed','shipped','refunded')"

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def ta(question, db=DB, anchor=None):
    """try_answer 的薄封装：默认用固定锚点，保证不同机器/日期结果一致。"""
    return metrics.try_answer(question, db,
                              anchor_dt=anchor or (ANCHOR if db == DB else ANCHOR2))


def sql_of(res):
    return (res or {}).get("sql") or ""


def skipped(res):
    return bool(res and res.get("skip") and not res.get("sql"))


def query(sql, db=DB):
    rows, _cols, err = dbmod.execute(sql, db, 100)
    if err:
        raise RuntimeError("只读查询失败: %s\n%s" % (err, sql))
    return rows


def value(sql, db=DB):
    rows = query(sql, db)
    return (rows or [{}])[0].get("value") if rows else None


def close(a, b, tol=0.011):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


# ================================================================ 1. 时间
def test_time_parse():
    """能解析的时间表达 -> SQL 必须带正确区间（锚点 2026-06-01）。"""
    cases = [
        ("最近3个月的销售额", ("2026-04-01", "2026-07-01"), "最近3个月"),
        ("近3个月的销售额", ("2026-04-01", "2026-07-01"), "最近3个月"),
        ("最近7天销售额", ("2026-05-26", "2026-06-02"), "最近7天"),
        ("最近2周销售额", ("2026-05-19", "2026-06-02"), "最近2周"),
        ("最近1年的销售额", ("2026-01-01", "2027-01-01"), "最近1年"),
        ("2026年的销售额", ("2026-01-01", "2027-01-01"), "2026年"),
        ("2026-01的销售额", ("2026-01-01", "2026-02-01"), "2026-01"),
        ("2026/1的销售额", ("2026-01-01", "2026-02-01"), "2026-01"),
        ("6月销售额", ("2026-06-01", "2026-07-01"), "6月"),
        ("今年3月的销售额", ("2026-03-01", "2026-04-01"), "今年3月"),
        ("去年12月销售额", ("2025-12-01", "2026-01-01"), "去年12月"),
        ("本年度销售额", ("2026-01-01", "2027-01-01"), "今年"),
        ("上年度销售额", ("2025-01-01", "2026-01-01"), "去年"),
        ("当月销售额", ("2026-06-01", "2026-07-01"), "本月"),
        ("2026年度销售额", ("2026-01-01", "2027-01-01"), "2026年"),
    ]
    for q, (start, end), label in cases:
        res = ta(q)
        sql = sql_of(res)
        check("时间解析：%s -> 区间" % q,
              bool(sql) and start in sql and end in sql,
              "sql=%s skip=%s" % (sql[:110], res.get("skip")))
        check("时间解析：%s -> 标签" % q, res.get("time") == label,
              "实际=%s" % res.get("time"))

    # 真的按区间过滤：与独立黄金 SQL 比数值（不是全时段 31269.7）
    res = ta("最近3个月的销售额")
    sql, err = guard.guard_sql(sql_of(res), 100)
    got = value(sql)
    gold = value("SELECT ROUND(COALESCE(SUM(paid_amount),0),2) AS value "
                 "FROM 04_fact_order o WHERE " + PAID +
                 " AND o.order_time>='2026-04-01' AND o.order_time<'2026-07-01'")
    check("时间区间数值：最近3个月 == 独立黄金 SQL", close(got, gold),
          "实际=%s 黄金=%s" % (got, gold))

    # 裸月份必须用锚点年，不能推成上一年；推不出来（晚于截止月）就 skip
    res = ta("6月工单量", DB2)
    check("裸月份：demo_aftersale 6月不推成 2025",
          "2025" not in sql_of(res) and (not res.get("time") or "2025" not in str(res.get("time"))),
          "sql=%s time=%s skip=%s" % (sql_of(res)[:100], res.get("time"), res.get("skip")))
    check("裸月份：锚点年该月未到 -> skip（不返回 0 冒充）",
          skipped(res) and "晚于数据截止月" in (res.get("skip") or ""),
          "实际=%s" % (res,))


def test_time_unsupported_skip():
    """解析不了的时间语义必须 skip，禁止当全时段。"""
    qs = [
        "上季度销售额", "本季度的销售额", "过去半年的销售额", "本财年的销售额",
        "最近一周的销售额", "最近一个月的销售额", "上半年销售额",
        "2026年第一季度的销售额", "今天销售额多少", "下个月销售额",
        "2026-01-05的销售额", "1月5日的销售额", "最近3个小时的销售额",
        "前年的销售额", "明年的销售额", "第3周的销售额",
    ]
    for q in qs:
        res = ta(q)
        check("时间不冒充：%s -> skip" % q, skipped(res),
              "实际=%s" % ({"skip": (res or {}).get("skip"),
                            "sql": sql_of(res)[:80]},))

    # 维度「月份」不能被时间守卫误伤（它是 GROUP BY，不是时间过滤）
    for q in ("各月份的销售额", "每个月的销售额"):
        res = ta(q)
        sql = sql_of(res)
        check("月份维度不误伤：%s 仍走指标路径" % q,
              bool(sql) and "GROUP BY" in sql and "DATE_FORMAT" in sql,
              "skip=%s" % (res or {}).get("skip"))


# ================================================================ 2. 多值/冲突
def test_multi_value_and_conflict():
    res = ta("北京和上海的销售额")
    sql = sql_of(res)
    check("同维度多值合并 IN：北京和上海",
          "o.receiver_city IN ('北京', '上海')" in sql,
          "sql=%s" % sql[:160])
    check("同维度多值不再 AND 成恒假",
          "o.receiver_city = '北京' AND o.receiver_city = '上海'" not in sql,
          "sql=%s" % sql[:160])
    check("同维度多值 filters 保留两个值",
          [(f.get("dim"), f.get("value")) for f in (res.get("filters") or [])]
          == [("city", "北京"), ("city", "上海")],
          "filters=%s" % (res.get("filters"),))
    sql, err = guard.guard_sql(sql, 100)
    got = value(sql)
    gold = value("SELECT ROUND(COALESCE(SUM(paid_amount),0),2) AS value "
                 "FROM 04_fact_order o WHERE " + PAID +
                 " AND o.receiver_city IN ('北京','上海')")
    check("同维度多值 IN 数值 == 独立黄金 SQL", close(got, gold),
          "实际=%s 黄金=%s" % (got, gold))

    # 单值仍用 =，不退化
    res = ta("深圳的销售额")
    check("单值过滤不受影响", "o.receiver_city = '深圳'" in sql_of(res),
          "sql=%s" % sql_of(res)[:120])

    # 与指标自身 status_group 冲突 -> skip（绝不能返回 0.0）
    res = ta("cancelled 的销售额")
    check("口径冲突：cancelled 的销售额 -> skip",
          skipped(res) and "冲突" in (res.get("skip") or ""),
          "实际=%s" % (res,))
    if skipped(res):
        check("口径冲突：不再拼出 IN(paid) AND status='cancelled'",
              "AND o.order_status = 'cancelled'" not in (res.get("sql") or ""),
              "sql=%s" % (res.get("sql") or "")[:120])
    # 同口径内的取值仍可过滤
    res = ta("closed 的工单量", DB2)
    check("口径内取值：closed 的工单量可过滤", "t.status = 'closed'" in sql_of(res),
          "skip=%s sql=%s" % (res.get("skip"), sql_of(res)[:120]))
    # 口径外的取值 -> skip（该指标的 dims 里没有 status 也算"不支持"，同样是回退）
    res = ta("open 的平均处理时长", DB2)
    check("口径冲突：open 的平均处理时长 -> skip",
          skipped(res) and ("冲突" in (res.get("skip") or "")
                            or "不支持按" in (res.get("skip") or "")),
          "实际=%s" % (res,))


# ================================================================ 3. 单字实体
def test_single_char_entity():
    res = ta("高优先级的工单量", DB2)
    check("单字实体：高优先级的工单量 -> skip（不能返回全库 12）",
          skipped(res), "实际=%s" % (res,))
    # 证据：全库 12、high 实际 4，静默返回 12 就是"看起来对的错数字"
    full = value("SELECT COUNT(DISTINCT t.ticket_id) AS value FROM 03_fact_ticket t", DB2)
    high = value("SELECT COUNT(DISTINCT t.ticket_id) AS value FROM 03_fact_ticket t "
                 "WHERE t.priority='high'", DB2)
    check("单字实体：全库值与 high 值确实不同（12 vs 4）",
          full == 12 and high == 4, "full=%s high=%s" % (full, high))

    res = ta("A 品牌的销售额")
    check("单字实体：A 品牌的销售额 -> skip", skipped(res), "实际=%s" % (res,))

    # 合法问法不能因为单字守卫被误伤
    for q in ("帮我查下销售额", "营业额有多少", "深圳这个城市营业额多少",
              "分析各城市的销售额", "一共有多少订单"):
        res = ta(q)
        check("单字守卫不误伤：%s 仍走指标路径" % q, bool(sql_of(res)),
              "skip=%s sql=%s" % (res.get("skip"), sql_of(res)[:100]))


# ================================================================ 4. 截断透明
def test_truncation():
    total_channels = value(
        "SELECT COUNT(*) AS value FROM (SELECT o.channel FROM 04_fact_order o "
        "WHERE " + PAID + " GROUP BY o.channel) t")
    ctx = {"catalog_dir": CATALOG, "timeout_s": 60, "dry_run": False}

    def run(question, max_rows):
        return plugin.run({"db": DB, "question": question, "max_rows": max_rows},
                          dict(ctx))

    r = run("各渠道的销售额", 2)
    d = r.get("data") or {}
    check("截断：max_rows=2 仍 ok=True 但必须带 truncated",
          bool(r.get("ok")) and d.get("truncated") is True,
          "ok=%s truncated=%s" % (r.get("ok"), d.get("truncated")))
    check("截断：row_count=2、row_limit=2",
          d.get("row_count") == 2 and d.get("row_limit") == 2,
          "row_count=%s row_limit=%s" % (d.get("row_count"), d.get("row_limit")))
    check("截断：notice 明确写已截断",
          "已截断" in (d.get("notice") or ""), "notice=%s" % (d.get("notice"),))
    answer = rendermod.build_answer("各渠道的销售额", "nl2s", r)
    # 2026-11-25 对齐渲染层新契约（tests/unit/test_render_export.py）：
    # 截断尾注单一来源 = "最多只取 N 行…看不到全部"，旧句式"已截断，仅展示前 N 行"已废止。
    check("截断：回答末尾提示查询侧上限",
          "最多只取 2 行" in answer and "看不到全部" in answer,
          "answer=%s" % answer[-140:])
    check("截断：真实分组数 > 返回行数（确实被截断）",
          isinstance(total_channels, int) and total_channels > 2,
          "channel_count=%s" % (total_channels,))

    r = run("各渠道的销售额", 100)
    d = r.get("data") or {}
    check("截断：max_rows 足够时 truncated=False 且不丢行",
          d.get("truncated") is False and d.get("row_count") == total_channels,
          "truncated=%s row_count=%s total=%s"
          % (d.get("truncated"), d.get("row_count"), total_channels))
    answer = rendermod.build_answer("各渠道的销售额", "nl2s", r)
    check("截断：未截断时不误加提示", "截断" not in answer,
          "answer=%s" % answer[-140:])

    r = run("前5个品牌的销售额", 2)
    d = r.get("data") or {}
    check("截断：「前5个」被 max_rows=2 收紧也算截断",
          d.get("truncated") is True and d.get("row_count") == 2,
          "truncated=%s row_count=%s" % (d.get("truncated"), d.get("row_count")))

    r = run("销售额是多少", 2)
    d = r.get("data") or {}
    check("截断：标量聚合不误报截断",
          d.get("truncated") is False and d.get("row_count") == 1,
          "truncated=%s row_count=%s" % (d.get("truncated"), d.get("row_count")))


# ================================================================ 5. lint
def _lint_mutated(mutate, base="demo_aftersale.json"):
    sem = json.load(open(os.path.join(SEMANTICS, base), encoding="utf-8"))
    mutate(sem)
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(sem, f, ensure_ascii=False)
        errs, _warns = semantics_lint.lint(path, CATALOG)
        return errs
    finally:
        os.unlink(path)


def test_lint():
    # 现有 3 份 semantics（2 个真实库 + 模板）必须仍是 0 错误
    for name in ("demo_aftersale.json", "excel_import.json", "_template.json"):
        errs, _warns = semantics_lint.lint(os.path.join(SEMANTICS, name), CATALOG)
        check("lint 现网配置 0 错误：%s" % name, not errs, str(errs[:3]))

    cases = [
        ("joins 引用不存在的表",
         lambda s: s["joins"].__setitem__(
             "a", "JOIN 99_dim_missing a ON t.agent_id = a.agent_id"),
         "99_dim_missing"),
        ("维度 expr 别名拼错",
         lambda s: s["dimensions"][0].__setitem__("expr", "p.team"),
         "未声明的别名"),
        ("状态占位符大写 {status:CLOSED}",
         lambda s: s["metrics"][2].__setitem__(
             "filters", ["t.status IN {status:CLOSED}"]),
         "{status:CLOSED}"),
        ("状态占位符拼错 {status_group:closed}",
         lambda s: s["metrics"][2].__setitem__(
             "filters", ["t.status IN {status_group:closed}"]),
         "{status_group:closed}"),
        ("join 条件列名拼错",
         lambda s: s["joins"].__setitem__(
             "a", "JOIN 01_dim_agent a ON t.agent_id = a.nosuch_col"),
         "nosuch_col"),
        ("未定义的状态组",
         lambda s: s["metrics"][2].__setitem__(
             "filters", ["t.status IN {status:nosuch}"]),
         "nosuch"),
    ]
    for label, mutate, expect in cases:
        errs = _lint_mutated(mutate)
        joined = "；".join(errs)
        check("lint 拦住坏配置：%s" % label, bool(errs) and expect in joined,
              "errors=%s" % (errs[:3],))


# ================================================================ 6. 错误码
def test_error_code_fidelity():
    e = plugin._fail("LLM_UNAVAILABLE", "AI 服务熔断保护中：x", "", 0)
    check("错误码保真：LLM_UNAVAILABLE 不被改写成 INTERNAL",
          (e.get("error") or {}).get("code") == "LLM_UNAVAILABLE",
          "实际=%s" % (e.get("error") or {}).get("code"))
    e = plugin._fail("MY_UNREGISTERED_CODE", "boom", "", 0)
    check("错误码保真：未登记码保留原值",
          (e.get("error") or {}).get("code") == "MY_UNREGISTERED_CODE",
          "实际=%s" % (e.get("error") or {}).get("code"))
    check("错误码保真：未登记码的 hint 标注未登记",
          "未登记" in ((e.get("error") or {}).get("hint") or ""),
          "hint=%s" % (e.get("error") or {}).get("hint"))

    # 端到端：LLM 熔断时 _run 应返回 LLM_UNAVAILABLE 信封（不调真实 LLM，mock 掉生成）
    def fake_gen(*_a, **_k):
        raise RuntimeError("熔断保护中（测试桩）")

    ctx = {"catalog_dir": CATALOG, "timeout_s": 60, "dry_run": False}
    with mock.patch.object(plugin, "generate_sql", fake_gen), \
            mock.patch.object(dbmod, "llm_available", lambda: True):
        env = plugin.run({"db": DB, "question": "评价里有多少条低分评价",
                          "max_rows": 100}, dict(ctx))
    code = (env.get("error") or {}).get("code") if not env.get("ok") else "ok"
    check("错误码端到端：熔断 -> LLM_UNAVAILABLE（不是 INTERNAL）",
          code == "LLM_UNAVAILABLE", "code=%s env=%s" % (code, env.get("error")))


# ================================================================ 7. columns
def test_columns_out_of_selection():
    problems, detail = colmod.check_columns(
        "SELECT 09_fact_review.fake_col FROM 09_fact_review",
        CATALOG, DB, ["04_fact_order"])
    check("列名校验：选中表之外的真表假列也要报错",
          bool(problems) and "fake_col" in detail, "problems=%s" % (problems,))
    problems, _d = colmod.check_columns(
        "SELECT `09_fact_review`.`fake_col` FROM `09_fact_review`",
        CATALOG, DB, ["04_fact_order"])
    check("列名校验：反引号写法的假列也报错", bool(problems),
          "problems=%s" % (problems,))
    problems, _d = colmod.check_columns(
        "SELECT 09_fact_review.rating FROM 09_fact_review",
        CATALOG, DB, ["04_fact_order"])
    check("列名校验：真实列不误报", not problems, "problems=%s" % (problems,))
    problems, _d = colmod.check_columns(
        "SELECT o.order_id, x.brand FROM 04_fact_order o "
        "JOIN 03_dim_product x ON o.order_id = x.product_id",
        CATALOG, DB, ["04_fact_order"])
    check("列名校验：JOIN 未选中真表不误杀别名", not problems,
          "problems=%s" % (problems,))


def main():
    # 依赖检查：没有 MySQL 时给出明确原因，而不是一串 traceback
    try:
        dbmod.execute("SELECT 1", DB, 1)
    except Exception as e:  # noqa: BLE001
        print("连不上 MySQL（%s），本套件需要只读连接：%s: %s"
              % (DB, type(e).__name__, e))
        return 2

    test_time_parse()
    test_time_unsupported_skip()
    test_multi_value_and_conflict()
    test_single_char_entity()
    test_truncation()
    test_lint()
    test_error_code_fidelity()
    test_columns_out_of_selection()

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-52s %s" % ("OK" if ok else "FAIL", name, str(detail)[:100]))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
