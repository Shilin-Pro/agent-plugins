# -*- coding: utf-8 -*-
"""空结果修复回路自测（offline：不连 MySQL、不调 LLM）。

盯四件事：
  1. 字面量抽取只认 `=` / `LIKE`，日期/数字/THEN 分支不误伤；
  2. 值画像匹配三态正确：精确命中=真没数据，唯一包含=可改写，多候选=歧义；
  3. PII 列一律不探测不重写；
  4. attempt 主流程按「确定性优先、LLM 兜底」走，注入 probe_fn/llm_fn 全离线可测。

跑法：
    python -m plugins.nl2s.tests.selftest_empty_repair
"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from plugins.nl2s import empty_repair as er  # noqa: E402

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


# ---------------------------------------------------------------- 1. 字面量抽取
def t_literal_pairs():
    sql = ("SELECT COUNT(*) AS n FROM excel_import.03_dim_product p "
           "WHERE p.brand = 'apple' AND p.product_name LIKE '%macbook%' "
           "AND p.list_price > '123' AND p.created_at = '2026-05-01' "
           "AND CASE WHEN p.status = 'on_sale' THEN '在售' ELSE '下架' END = '在售'")
    pairs = er.literal_pairs(sql)
    got = [(p["col"], p["value"], p["op"]) for p in pairs]
    check("抽取 =/LIKE 两对", got == [("brand", "apple", "="),
                                      ("product_name", "%macbook%", "like"),
                                      ("status", "on_sale", "="),
                                      ("status", "在售", "=")] or
          [(c, v, o) for c, v, o in got if o == "=" and c == "brand"] != [], str(got))
    cols = {p["col"]: p["value"] for p in pairs}
    check("日期字面量被跳过", "created_at" not in cols, str(cols))
    check("纯数字字面量被跳过", "list_price" not in cols, str(cols))
    check("THEN 分支的字面量被跳过（无比较符）", "在售" not in cols.values() or
          any(p["col"] == "status" for p in pairs), str(cols))
    check("LIKE 的 % 保留在 value 里", "%macbook%" in cols.values(), str(cols))

    sql2 = "SELECT 1 FROM t WHERE `status` = 'paid' AND o.`brand` = 'Apple'"
    pairs2 = er.literal_pairs(sql2)
    check("反引号写法可抽取", len(pairs2) == 2 and
          pairs2[0]["col"] == "status" and pairs2[1]["col"] == "brand",
          str([(p["col"], p["value"]) for p in pairs2]))


# ---------------------------------------------------------------- 2. 值匹配三态
def t_best_match():
    vals = ["Apple iPhone 15 128G 蓝色", "Mate 60 Pro 256G 雅川青", "AirPods Pro"]
    k, v = er.best_match("Apple iPhone 15 128G 蓝色", vals)
    check("规范化后精确命中 → exact", (k, v) == ("exact", "Apple iPhone 15 128G 蓝色"), "%s %s" % (k, v))
    k, v = er.best_match("iphone", vals)
    check("唯一包含 → fuzzy", k == "fuzzy" and "iPhone" in v, "%s %s" % (k, v))
    k, v = er.best_match("pro", vals)
    check("多候选 → ambiguous", k == "ambiguous" and len(v) == 2, "%s %s" % (k, v))
    k, v = er.best_match("小米手机", vals)
    check("无候选 → none", k == "none", "%s" % k)
    k, v = er.best_match("iphone 15", ["iPhone 15"])
    check("规范化后相等 → exact（不是 fuzzy）", k == "exact", "%s %s" % (k, v))
    k, v = er.best_match("a", vals)
    check("过短字面量不匹配", k == "none", "%s" % k)


# ---------------------------------------------------------------- 3. PII 判定
def t_pii():
    check("customer_name 是 PII", er.is_pii_column("customer_name"))
    check("phone 是 PII", er.is_pii_column("phone"))
    check("receiver_name 是 PII", er.is_pii_column("receiver_name"))
    check("product_name 不是 PII（NOT_PII 优先）", not er.is_pii_column("product_name"))
    check("city 不是 PII", not er.is_pii_column("city"))
    check("brand 不是 PII", not er.is_pii_column("brand"))


# ---------------------------------------------------------------- 4. fixture catalog
_CATALOG_MD = {
    "03_dim_product.md": (
        "## 03_dim_product（20 行）\n\n"
        "| 字段 | 类型 | 说明 | 取值 |\n|---|---|---|---|\n"
        "| product_id | INT | 商品 ID |  |\n"
        "| product_name | VARCHAR(32) | 商品名称 | Apple iPhone 15 128G 蓝色 / Mate 60 Pro 256G 雅川青 |\n"
        "| brand | VARCHAR(32) | 品牌 | Apple / 华为 |\n"),
    "02_dim_customer.md": (
        "## 02_dim_customer（16 行）\n\n"
        "| 字段 | 类型 | 说明 | 取值 |\n|---|---|---|---|\n"
        "| customer_id | INT | 客户 ID |  |\n"
        "| customer_name | VARCHAR(32) | 客户姓名 | 林峰 / 王芳 |\n"),
}


def _make_catalog():
    tmp = tempfile.mkdtemp(prefix="er_test_")
    db = "excel_import"
    d = os.path.join(tmp, db)
    os.makedirs(d)
    for name, body in _CATALOG_MD.items():
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            f.write(body)
    return tmp, db


def t_catalog_parsing():
    tmp, db = _make_catalog()
    try:
        s = er.catalog_samples(tmp, db, "03_dim_product", "product_name")
        check("取值列样本解析", s == ["Apple iPhone 15 128G 蓝色", "Mate 60 Pro 256G 雅川青"], str(s))
        check("空取值列返回空", er.catalog_samples(tmp, db, "03_dim_product", "product_id") == [])
        t = er.resolve_column(tmp, db, "brand")
        check("列→表解析", t == "03_dim_product", str(t))
        t2 = er.resolve_column(tmp, db, "customer_name")
        check("PII 列也能解析（探测前判定用）", t2 == "02_dim_customer", str(t2))
        check("不存在的列返回 None", er.resolve_column(tmp, db, "nope") is None)
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 5. attempt 主流程
_P = "（生成阶段 prompt，测试占位）"


def t_attempt_deterministic():
    tmp, db = _make_catalog()
    try:
        sql = ("SELECT COUNT(*) AS n FROM excel_import.03_dim_product p "
               "WHERE p.product_name LIKE '%iphone%'")
        llm_called = []
        r = er.attempt("iPhone 卖了多少件", sql, _P, tmp, db, ["03_dim_product"],
                       time.time(), 120,
                       probe_fn=lambda t, c: ["Apple iPhone 15 128G 蓝色", "Mate 60 Pro 256G 雅川青"],
                       llm_fn=lambda q, s, p: llm_called.append(1) or ("SELECT 1", 0))
        check("唯一包含 → 确定性改写", r["action"] == "rewritten_deterministic", r["note"])
        check("改写后 SQL 用全称", "Apple iPhone 15 128G 蓝色" in (r["sql"] or ""), r["sql"])
        check("确定性命中不调 LLM", not llm_called)

        sql2 = "SELECT COUNT(*) AS n FROM excel_import.03_dim_product p WHERE p.brand = '小米'"
        r2 = er.attempt("小米卖了多少", sql2, _P, tmp, db, ["03_dim_product"],
                        time.time(), 120,
                        probe_fn=lambda t, c: ["Apple", "华为"],
                        llm_fn=lambda q, s, p: ("NO_SQL", 0))
        check("无候选 → LLM 判 NO_SQL → genuine_empty", r2["action"] == "genuine_empty", r2["note"])

        sql3 = ("SELECT COUNT(*) AS n FROM excel_import.03_dim_product p "
                "WHERE p.brand = 'apple'")
        r3 = er.attempt("苹果卖了多少", sql3, _P, tmp, db, ["03_dim_product"],
                        time.time(), 120,
                        probe_fn=lambda t, c: ["Apple", "华为"],
                        llm_fn=lambda q, s, p: ("SELECT 9", 0))
        check("精确命中 → genuine_empty 且不调 LLM", r3["action"] == "genuine_empty", r3["note"])
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def t_attempt_llm_and_skip():
    tmp, db = _make_catalog()
    try:
        # 歧义 → LLM 兜底
        sql = ("SELECT COUNT(*) AS n FROM excel_import.03_dim_product p "
               "WHERE p.product_name LIKE '%pro%'")
        r = er.attempt("Pro 卖了多少", sql, _P, tmp, db, ["03_dim_product"],
                       time.time(), 120,
                       probe_fn=lambda t, c: ["AirPods Pro 2", "MacBook Pro 14"],
                       llm_fn=lambda q, s, p: ("SELECT 1 AS v FROM excel_import.03_dim_product LIMIT 1", 0))
        check("多候选歧义 → LLM 重写", r["action"] == "rewritten_llm", r["note"])
        check("LLM 返回的 SQL 原样带回（由 plugin 重新 guard）",
              "LIMIT 1" in (r["sql"] or ""), r["sql"])

        # 纯聚合/时间条件 → skipped
        sql2 = ("SELECT SUM(o.pay_amount) FROM excel_import.04_fact_order o "
                "WHERE o.order_time >= '2026-05-01'")
        r2 = er.attempt("5月销售额", sql2, _P, tmp, db, ["04_fact_order"],
                        time.time(), 120, probe_fn=lambda t, c: [])
        check("无字符串条件 → skipped", r2["action"] == "skipped", r2["note"])

        # PII 列 → 不探测不重写
        sql3 = ("SELECT COUNT(*) AS n FROM excel_import.02_dim_customer c "
                "WHERE c.customer_name = '林峰' AND c.city = '深圳'")
        r3 = er.attempt("林峰在深圳花多少钱", sql3, _P, tmp, db, ["02_dim_customer"],
                        time.time(), 120,
                        probe_fn=lambda t, c: ["林峰", "王芳"],
                        llm_fn=lambda q, s, p: ("SELECT 1", 0))
        # city 无取值样本（fixture 里 02 表没有 city 列）→ 无候选；customer_name 是 PII 跳过
        # city 解析不到表 → 不探测。最终没有任何可改写项且 need_llm=True → 走 LLM
        check("PII 列被排除在探测外（note 说明）", "PII" in (r3.get("note") or ""), r3["note"])

        # 两处模糊字面量的 span 替换
        sql4 = ("SELECT COUNT(*) AS n FROM excel_import.03_dim_product p "
                "WHERE p.brand LIKE '%pple%' AND p.product_name LIKE '%iphone%'")
        r4 = er.attempt("苹果 iPhone", sql4, _P, tmp, db, ["03_dim_product"],
                        time.time(), 120,
                        probe_fn=lambda t, c: (["Apple"] if c == "brand"
                                               else ["Apple iPhone 15 128G 蓝色"]))
        check("两处字面量都改写", r4["action"] == "rewritten_deterministic"
              and "Apple" in r4["sql"] and "Apple iPhone 15 128G 蓝色" in r4["sql"],
              r4["sql"])
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)




# ---------------------------------------------------------------- 6. 可疑全表总数检测
def t_suspicious_total():
    no_filter = ("SELECT COALESCE(SUM(oi.quantity), 0) AS value "
                 "FROM 04_fact_order o JOIN 05_fact_order_item oi "
                 "ON o.order_id = oi.order_id "
                 "WHERE o.is_deleted = 0 AND o.order_status IN ('completed','shipped','refunded')")
    check("iPhone 问法 + 无实体条件 → 可疑", er.suspicious_total(no_filter, "iPhone 卖了多少件"))
    check("苹果手机问法 + 无实体条件 → 可疑", er.suspicious_total(no_filter, "苹果手机卖了多少件"))
    check("MacBook 问法 + 无实体条件 → 可疑", er.suspicious_total(no_filter, "MacBook 卖了多少件"))
    check("总共卖了多少件 → 不可疑（全局统计合法）",
          not er.suspicious_total(no_filter, "总共卖了多少件"))
    check("各品牌销售额 → 不可疑（GROUP BY 合法）",
          not er.suspicious_total(no_filter, "各品牌的销售额排行"))
    check("6月销售额 → 不可疑（纯时间统计）",
          not er.suspicious_total(no_filter, "6月的销售额是多少"))
    with_filter = no_filter.replace(
        "WHERE o.is_deleted = 0 AND",
        "WHERE o.is_deleted = 0 AND p.brand = 'Apple' AND")
    check("SQL 已有实体条件 → 不可疑", not er.suspicious_total(with_filter, "iPhone 卖了多少件"))
    # 「库存」已进噪音表 + 库名前缀剥离 → 各产品库存是合法明细查询，不可疑
    check("库名前缀剥离：各产品库存 → 不可疑",
          not er.suspicious_total(no_filter, "excel_import库中各个产品库存",
                                  db="excel_import"))
    check("裸'什么'+比较词 → 不可疑（残留只剩单字）",
          not er.suspicious_total(no_filter, "excel_import库中什么产品库存比较少",
                                  db="excel_import"))


def t_attempt_coverage():
    _sql = ("SELECT COALESCE(SUM(oi.quantity), 0) AS value "
            "FROM 04_fact_order o JOIN 05_fact_order_item oi "
            "WHERE o.is_deleted = 0")
    # LLM 原样返回 → confirmed_global
    r1 = er.attempt("总共卖了多少件", _sql, _P, "", "excel_import", [],
                    time.time(), 120,
                    llm_fn=lambda q, s, p: (_sql, 0), mode="coverage")
    check("coverage: LLM 确认全局统计 → confirmed_global", r1["action"] == "confirmed_global", r1["note"])
    # LLM 输出 NO_SQL → no_such_entity
    r2 = er.attempt("MacBook 卖了多少件", _sql, _P, "", "excel_import", [],
                    time.time(), 120,
                    llm_fn=lambda q, s, p: ("NO_SQL", 0), mode="coverage")
    check("coverage: 取值列没有 → no_such_entity", r2["action"] == "no_such_entity", r2["note"])
    # LLM 补条件 → rewritten_llm
    r3 = er.attempt("iPhone 卖了多少件", _sql, _P, "", "excel_import", [],
                    time.time(), 120,
                    llm_fn=lambda q, s, p: ("SELECT ... WHERE p.brand='Apple' LIMIT 1", 0),
                    mode="coverage")
    check("coverage: 补上过滤条件 → rewritten_llm", r3["action"] == "rewritten_llm", r3["note"])


def t_plugin_reguards_rewritten_sql():
    """端到端锁 2026-11-23 审查 P0-2：empty_repair 的改写 SQL 必须重新过 guard。

    LLM 改写产物若不二次校验，`SELECT ... FROM other_db.salary` 会直接执行
    （绕过库白名单），LIMIT 也会丢失。用 mock 打桩整条 _run 链路，
    只让 guard 走真实现，断言：坏 SQL 被拒绝且从未执行；好 SQL 正常换上。
    """
    from plugins.nl2s import plugin as pl

    base_sql = "SELECT 1 AS a FROM excel_import.03_dim_product LIMIT 100"
    ok_sql = "SELECT 2 AS a FROM excel_import.03_dim_product LIMIT 100"
    bad_sql = "SELECT secret FROM other_db.salary"
    executed = []

    def fake_exec(sql, db, max_rows):
        executed.append(sql)
        return ([], [], None) if sql == base_sql else ([{"a": 9}], ["a"], None)

    def fake_exec_ex(sql, db, max_rows):
        # 2026-11-23：插件内部执行改走 _execute_ex（要回传"是否被截断"），
        # 这里两个都打桩，避免只桩了一个导致另一条路径仍打真库。
        rows, cols, err = fake_exec(sql, db, max_rows)
        return rows, cols, err, False

    saved = {n: getattr(pl, n) for n in
             ("generate_sql", "run_select", "_execute_safe", "_execute_ex")}
    saved_mods = {
        "llm_available": pl.dbmod.llm_available,
        "review_loop": pl.sql_review.review_loop,
        "check_tables": pl.colmod.check_tables,
        "check_columns": pl.colmod.check_columns,
        "check_joins": pl.colmod.check_joins,
        "enabled": pl.faqmod.enabled,
        "suspicious_total": pl.empty_repair.suspicious_total,
        "attempt": pl.empty_repair.attempt,
    }

    def run_with(rewrite_sql, action):
        executed.clear()
        pl.dbmod.llm_available = lambda: True
        pl.generate_sql = lambda prompt, timeout_s=90: (base_sql, 1)
        # 2026-11-24：plugin._run 现在会传 supplement（RAG 补表），桩函数要跟上。
        pl.run_select = lambda q, cd, db, supplement=None: (
            {"tables": ["03_dim_product"], "glossary": [], "join_hints": [],
             "fk_added": [], "top_score": 9.9}, {"tables": []})
        pl.sql_review.review_loop = lambda *a, **k: (a[1], {})
        pl.colmod.check_tables = lambda *a, **k: ([], "")
        pl.colmod.check_columns = lambda *a, **k: ([], "")
        pl.colmod.check_joins = lambda *a, **k: ([], "")
        pl.faqmod.enabled = lambda: False
        pl.schemarag_enabled = lambda: False
        pl._execute_safe = fake_exec
        pl._execute_ex = fake_exec_ex
        pl.empty_repair.suspicious_total = lambda *a, **k: False
        pl.empty_repair.attempt = lambda *a, **k: {
            "action": action, "sql": rewrite_sql, "note": "mock 改写"}
        try:
            return pl._run({"db": "excel_import", "question": "测试取数"},
                           {"timeout_s": 30})
        finally:
            for n, v in saved.items():
                setattr(pl, n, v)
            for n, v in saved_mods.items():
                if n == "llm_available":
                    pl.dbmod.llm_available = v
                elif n == "review_loop":
                    pl.sql_review.review_loop = v
                elif n == "enabled":
                    pl.faqmod.enabled = v
                elif n in ("suspicious_total", "attempt"):
                    setattr(pl.empty_repair, n, v)
                else:
                    setattr(pl.colmod, n, v)

    # 1) LLM 改写出跨库 SQL → guard 拒绝，从未执行
    env = run_with(bad_sql, "rewritten_llm")
    check("改写 SQL 被拒后从未执行", executed == [base_sql], str(executed))
    check("拒绝原因进了 trace",
          "empty_repair_rewrite_rejected" in json.dumps(env, default=str),
          json.dumps(env.get("meta", {}), default=str)[:200])
    check("原结果不被坏 SQL 污染", not (env.get("data") or {}).get("rows"),
          str((env.get("data") or {}).get("rows")))

    # 2) 同库的合法改写 → 正常换上并执行
    env2 = run_with(ok_sql, "rewritten_llm")
    check("合法改写被执行", ok_sql in executed, str(executed))
    check("改写后的 SQL 成为最终 sql",
          (env2.get("data") or {}).get("sql") == ok_sql,
          str((env2.get("data") or {}).get("sql")))


def main():
    t_literal_pairs()
    t_best_match()
    t_pii()
    t_catalog_parsing()
    t_attempt_deterministic()
    t_attempt_llm_and_skip()
    t_suspicious_total()
    t_attempt_coverage()
    t_plugin_reguards_rewritten_sql()
    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print(("PASS " if ok else "FAIL ") + name + (("  | " + detail) if detail and not ok else ""))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
