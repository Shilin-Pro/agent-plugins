# -*- coding: utf-8 -*-
"""缓存同义归一的回归：不同实体值不许互相命中。

背景（2026-11-18）
------------------
`normalize_syn` 原先只抽「实体类别 + 数量 + 排序」，不抽具体值，导致
「深圳有多少订单」和「广州有多少订单」归成同一个特征 `#数量|订单`。
实测后者命中前者的 SQL，静默返回另一个城市的数字——这正是 qcache.py
自己写的「漏命中只是慢，误命中是给错答案」。

本测试盯两件事：
  1. 不同值 -> 不同特征，且 lookup 不命中；
  2. 无具体值的同义问法 -> 仍然命中（别把缓存修没了）。

跑法：
  python -m platform_app.tests.selftest_cache_match
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from platform_app.qcache import normalize_syn  # noqa: E402
from platform_app.store import Store  # noqa: E402

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def main():
    # ---- 1. 特征层面：不同值必须分开
    pairs_diff = [
        ("深圳有多少订单", "广州有多少订单"),
        ("北京有多少订单", "上海有多少订单"),
        ("罗技鼠标卖了多少", "华为手机卖了多少"),
        ("深圳的客户数量", "广州的客户数量"),
    ]
    for a, b in pairs_diff:
        sa, sb = normalize_syn(a), normalize_syn(b)
        check("不同值不同特征：%s / %s" % (a, b), sa != sb, "%s vs %s" % (sa, sb))

    # ---- 2. 特征层面：同义问法必须仍然一致
    pairs_same = [
        ("订单总数", "有多少订单"),
        ("深圳的客户数量", "深圳客户数"),
        ("每个城市有多少订单", "每个城市订单总数是多少"),
    ]
    for a, b in pairs_same:
        sa, sb = normalize_syn(a), normalize_syn(b)
        check("同义仍然一致：%s / %s" % (a, b), sa == sb, "%s vs %s" % (sa, sb))

    # ---- 3. 无具体值的问法，不该被硬塞进值
    check("每个城市有多少订单 无值", "@" not in normalize_syn("每个城市有多少订单"),
          normalize_syn("每个城市有多少订单"))
    check("空串不炸", normalize_syn("") == "", repr(normalize_syn("")))

    # ---- 4. 缓存层：真实 lookup 不许跨城市命中
    # 临时库放在测试目录下并显式清理。
    # 不用 tempfile.mkdtemp() 的默认位置：本机 gettempdir() 会退化成当前工作目录，
    # 结果在项目根留下 selftest_cache_* 目录（实测被 git 误收进去过）。
    tmp_root = tempfile.mkdtemp(prefix="selftest_")  # 不落仓库：中断也不污染工作区
    os.makedirs(tmp_root, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="cache_", dir=tmp_root)
    try:
        dbp = os.path.join(tmp, "t.db")
        st = Store(dbp)
        sql = ("SELECT COUNT(*) n FROM 04_fact_order o "
               "JOIN 02_dim_customer c ON o.customer_id=c.customer_id "
               "WHERE c.city='深圳'")
        st.add_query_pattern("深圳有多少订单", "深圳有多少订单", "excel_import",
                             sql, ["04_fact_order", "02_dim_customer"], "nl2s",
                             1, "test", "fp_sz")
        from platform_app.qcache import QueryCache
        qc = QueryCache(st)

        pat, how = qc.lookup("深圳有多少订单", "excel_import")
        check("同问题仍然命中", pat is not None and how in ("exact", "syn"),
              "how=%s" % how)

        pat2, how2 = qc.lookup("广州有多少订单", "excel_import")
        check("跨城市不命中", pat2 is None, "how=%s pattern=%s"
              % (how2, (pat2 or {}).get("question")))

        pat3, how3 = qc.lookup("北京有多少订单", "excel_import")
        check("第三个城市也不命中", pat3 is None, "how=%s" % how3)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmp_root, ignore_errors=True)

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-42s %s" % ("OK" if ok else "FAIL", name, detail))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
