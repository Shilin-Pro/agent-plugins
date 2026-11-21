# -*- coding: utf-8 -*-
"""prompt 拼装自测：预算紧张时，主表绝不能被挤掉。

背景（真实事故）
----------------
「评分低于3分的评价有多少条」这道题，选表是正确的
（09_fact_review 命中且排第一），但拼 prompt 时为了多塞两张辅助表，
把主表 09_fact_review 整个丢掉了，prompt 里只剩 01_dim_category + 03_dim_product。
模型看不见 rating 字段，只能拿商品表硬凑：
    SELECT COUNT(*) FROM excel_import.03_dim_product WHERE rating < 3
→ 1054 报错 → 纠错时模型干脆回 NO_SQL → 用户看到「问题与本库无关」。
一个字段级错误，最终被包装成完全不相干的错误提示。

根因：_subsets 允许枚举「不含主表」的子集，评分只看（断边, 孤儿, 优先级和），
当丢掉主表能让断边数变好看时，主表就被牺牲了。

跑法：
    python -m plugins.nl2s.tests.selftest_prompt
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from plugins.nl2s import prompt_builder, selector  # noqa: E402

DB = "excel_import"
_HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = (os.environ.get("CATALOG_DIR")
           or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(_HERE))),
                           "data", "catalog"))

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def build(question, max_chars=prompt_builder.MAX_PROMPT_CHARS):
    index = selector.load_index(CATALOG, DB)
    glossary = selector.load_glossary(CATALOG, DB)
    relations = selector.load_relations(CATALOG, DB)
    d = selector.select_tables_detail(question, index, glossary=glossary,
                                      relations=relations, k=3, max_tables=4)
    prompt, meta = prompt_builder.build_prompt(
        question, [(t, "") for t in d["tables"]], catalog_dir=CATALOG, db=DB,
        max_rows=100, glossary_hits=d["glossary"], max_chars=max_chars)
    return d, prompt, meta


def main():
    # ---------- 1. _subsets 不变式：任何子集都必须含主表 ----------
    cases = [
        (["09_fact_review", "01_dim_category", "02_dim_customer", "03_dim_product"], []),
        (["04_fact_order", "05_fact_order_item"], ["04_fact_order.order_id = 05_fact_order_item.order_id"]),
        (["a", "b", "c"], ["a.x = b.x"]),
        (["solo"], []),
    ]
    for names, hints in cases:
        rank = {n: i for i, n in enumerate(names)}
        subs = prompt_builder._subsets(names, hints, rank)
        missing = [s for s in subs if names[0] not in s]
        check("主表必选：%s（%d 个子集）" % (names[0], len(subs)),
              not missing, "丢了 %d 个" % len(missing))
        check("子集不重复：%s" % names[0], len(subs) == len(set(subs)))
        # 主表必选 → 自由组合的只有其余 n-1 张
        check("子集规模覆盖：%s -> %d 个" % (names[0], 2 ** (len(names) - 1)),
              len(subs) == 2 ** (len(names) - 1), "实际 %d" % len(subs))

    # ---------- 2. 事故复现：评价题的 prompt 必须带主表和 rating ----------
    d, prompt, meta = build("评分低于3分的评价有多少条")
    check("选表：评价题第一张是 09_fact_review",
          d["tables"][0] == "09_fact_review", str(d["tables"]))
    check("prompt 含主表 09_fact_review", "09_fact_review" in prompt)
    check("prompt 含 rating 字段", "rating" in prompt)
    check("prompt 不超硬上限", len(prompt) <= prompt_builder.MAX_PROMPT_CHARS,
          "%d" % len(prompt))
    check("meta 记录的表与 prompt 一致",
          all(n in prompt for n in meta["tables_kept"]), str(meta["tables_kept"]))

    # ---------- 3. 预算极小：宁可只留主表，也不能丢主表 ----------
    d2, prompt2, meta2 = build("评分低于3分的评价有多少条", max_chars=900)
    check("小预算仍保留主表", "09_fact_review" in prompt2,
          "kept=%s" % meta2["tables_kept"])
    check("小预算不超上限", len(prompt2) <= 900, "%d" % len(prompt2))

    # ---------- 4. JOIN 提示不得指向没进 prompt 的表 ----------
    for q in ("每个城市的销售额", "各品牌的销量"):
        d3, p3, m3 = build(q)
        kept = set(m3["tables_kept"])
        bad = [h for h in m3["join_hints_used"]
               if not set(x.split(".")[0] for x in h.replace("=", " ").split()
                          if "." in x) <= kept]
        check("JOIN 提示只含已选表：%s" % q, not bad, str(bad))

    # ---------- 5. 空表输入不崩 ----------
    try:
        p4, m4 = prompt_builder.build_prompt("你好", [], catalog_dir=CATALOG,
                                             db=DB, max_rows=100)
        check("空表输入不崩", isinstance(p4, str) and len(p4) > 0)
    except Exception as e:  # noqa: BLE001
        check("空表输入不崩", False, "%s: %s" % (type(e).__name__, e))

    # ---------- 6. 父子分段（表级父段 + 字段级子段） ----------
    from plugins.nl2s import colindex  # noqa: E402

    doc = colindex.load_doc(CATALOG, DB, "04_fact_order")
    check("解析：04_fact_order 有 16 个字段", doc and len(doc.columns) == 16,
          "%d" % (len(doc.columns) if doc else -1))
    check("解析：主键 order_id", doc and doc.pk == "order_id", doc.pk if doc else "")
    check("解析：外键 customer_id→02_dim_customer",
          doc and ("customer_id", "02_dim_customer") in doc.fks, str(doc.fks if doc else ""))
    check("解析：channel 的枚举值被保留",
          doc and any(c.name == "channel" and "app" in c.values for c in doc.columns))

    must = set(doc.must_columns("最近30天每个渠道的应付金额")) if doc else set()
    check("必选：主键/外键在 must 里", {"order_id", "customer_id"} <= must, str(sorted(must)))
    check("必选：问时间时 order_time 在 must 里", "order_time" in must, str(sorted(must)))
    check("必选：问题点名的 channel 在 must 里", "channel" in must, str(sorted(must)))

    text, n = doc.render_for_budget("每个渠道的应付金额", 700)
    check("渲染：不超预算", len(text) <= 700, "%d" % len(text))
    check("渲染：相关字段带枚举值", "app" in text or "h5" in text)
    check("渲染：父段列出全部字段名（防编造列）", "total_amount" in text)
    check("渲染：至少给出 3 个完整字段块", n >= 3, "%d" % n)
    small, n0 = doc.render_for_budget("每个渠道的应付金额", 120)
    check("渲染：预算极小时不崩、不超限", len(small) <= 120 and n0 == 0, "%d/%d" % (len(small), n0))

    # 多表题：切分应比"整表优先"保住更多表，且不超硬上限
    d5, p5, m5 = build("每个快递公司的订单量")
    check("多表题：prompt 不超硬上限", len(p5) <= prompt_builder.MAX_PROMPT_CHARS, "%d" % len(p5))
    check("多表题：主表字段名齐全（含 express_company）", "express_company" in p5)
    check("多表题：相关字段带枚举值（顺丰/中通）",
          ("顺丰" in p5) or ("中通" in p5))
    check("多表题：render_mode 记录在 meta 里",
          m5.get("render_mode") in ("full", "colchunk", "compact"), str(m5.get("render_mode")))

    # 开关：关掉后不得出现 colchunk
    old = prompt_builder.COLUMN_CHUNKS
    try:
        prompt_builder.COLUMN_CHUNKS = False
        _d, _p, m6 = build("每个快递公司的订单量")
        check("开关关闭：不再使用 colchunk",
              m6.get("render_mode") != "colchunk", str(m6.get("render_mode")))
    finally:
        prompt_builder.COLUMN_CHUNKS = old

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-46s %s" % ("OK" if ok else "FAIL", name, detail))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
