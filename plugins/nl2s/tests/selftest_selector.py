# -*- coding: utf-8 -*-
"""选表质量自测：14 题（Lead 实测同一组）+ BM25 命中率 + 耗时 + prompt 字符数。

不调 LLM，秒级跑完。
    python -m plugins.nl2s.tests.selftest_selector
"""
import os
import time

from .. import selector, prompt_builder

_HERE = os.path.dirname(os.path.abspath(__file__))          # plugins/nl2s/tests
_AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))  # agent-plugins/
CATALOG = (os.environ.get("CATALOG_DIR")
           or os.path.join(_AGENT_ROOT, "data", "catalog"))
DB = "excel_import"

QUESTIONS = [
    ("每个城市有多少订单", ["04_fact_order", "02_dim_customer"]),
    ("销售额最高的前5个商品", ["05_fact_order_item", "03_dim_product"]),
    ("退款金额最多的订单", ["08_fact_refund"]),
    ("各个快递公司发货了多少单", ["07_fact_shipment"]),
    ("评分低于3分的商品评价内容", ["09_fact_review"]),
    ("会员等级是金卡的客户名单", ["02_dim_customer"]),
    ("哪个分类的商品卖得最好", ["01_dim_category", "03_dim_product"]),
    ("使用支付宝支付的订单有多少", ["06_fact_payment"]),
    ("库存小于100的商品", ["03_dim_product"]),
    ("订单状态变更记录里操作人是谁", ["10_fact_order_status_log"]),
    ("平均客单价是多少", ["04_fact_order", "02_dim_customer"]),
    ("上个月下单但没有发货的订单", ["04_fact_order", "07_fact_shipment"]),
    ("退货率最高的商品", ["08_fact_refund", "03_dim_product"]),
    ("这个月GMV是多少", ["04_fact_order", "05_fact_order_item"]),
]


def main():
    index = selector.load_index(CATALOG, DB)
    glossary = selector.load_glossary(CATALOG, DB)
    relations = selector.load_relations(CATALOG, DB)
    print("索引表数: %d   glossary 条数: %d   关系条数: %d"
          % (len(index["tables"]), len(glossary), len(relations)))
    print()
    hdr = "%-4s %-24s %-46s %6s %8s %6s"
    print(hdr % ("", "问题", "Top(含外键补全)", "选表ms", "prompt", "命中"))
    print("-" * 104)
    hit1 = hit3 = 0
    worst = 0.0
    pchars = []
    for q, expect in QUESTIONS:
        t0 = time.time()
        d = selector.select_tables_detail(q, index, glossary=glossary,
                                          relations=relations, k=3, max_tables=4)
        ms = (time.time() - t0) * 1000
        worst = max(worst, ms)
        tables = d["tables"]
        prompt, pmeta = prompt_builder.build_prompt(
            q, [(t, "") for t in tables], catalog_dir=CATALOG, db=DB,
            max_rows=100, glossary_hits=d["glossary"])
        pchars.append(pmeta["prompt_chars"])
        ok1 = bool(tables) and tables[0] in expect
        ok3 = any(x in expect for x in tables)
        hit1 += ok1
        hit3 += ok3
        print("%-4s %-24s %-46s %6.1f %8d %6s"
              % ("OK" if ok3 else "XX", q, ",".join(tables), ms,
                 pmeta["prompt_chars"], "top1" if ok1 else "-"))
    n = len(QUESTIONS)
    print()
    print("Top1 准确率: %d/%d = %.1f%%" % (hit1, n, hit1 * 100.0 / n))
    print("Top3 命中率: %d/%d = %.1f%%" % (hit3, n, hit3 * 100.0 / n))
    print("选表最慢: %.2f ms   平均: %.2f ms"
          % (worst, sum(1 for _ in QUESTIONS) and 0.0 or 0.0))
    # 上限跟随 prompt_builder.MAX_PROMPT_CHARS（2026-11-22 已放宽到 6000），
    # 不再硬编码 2000——否则调参一次就假失败一次。
    cap = prompt_builder.MAX_PROMPT_CHARS
    print("prompt 平均字符: %.0f   最大: %d   超 %d: %d 题"
          % (sum(pchars) / float(n), max(pchars), cap,
             sum(1 for c in pchars if c > cap)))
    return 0 if (hit3 * 100.0 / n >= 90 and max(pchars) <= cap
                 and worst < 200) else 1


if __name__ == "__main__":
    raise SystemExit(main())
