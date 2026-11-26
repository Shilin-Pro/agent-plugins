# -*- coding: utf-8 -*-
"""缓存的数据版本与角色范围：重新导入后不能还答旧结构。

盯三件事：
  1. 版本一致才命中；
  2. 版本变了 -> 不命中，重新沉淀会**更新**旧模式而不是被唯一索引丢掉；
  3. 角色不同不互相复用。
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from platform_app.qcache import QueryCache, data_version  # noqa: E402
from platform_app.store import Store  # noqa: E402

CASES = []
SQL = ("SELECT COUNT(*) AS n FROM 04_fact_order o "
       "JOIN 02_dim_customer c ON o.customer_id=c.customer_id WHERE c.city='深圳'")


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def main():
    root = tempfile.mkdtemp(prefix="selftest_")  # 不落仓库：中断也不污染工作区
    os.makedirs(root, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="cachever_", dir=root)
    try:
        # 造一个假 catalog，用 mtime 当版本
        cat = os.path.join(tmp, "catalog", "excel_import")
        os.makedirs(cat, exist_ok=True)
        idx = os.path.join(cat, "_index.json")
        open(idx, "w", encoding="utf-8").write('{"tables":[]}')
        v1 = data_version(os.path.join(tmp, "catalog"), "excel_import")
        check("能算出 catalog 版本", bool(v1), v1)

        st = Store(os.path.join(tmp, "p.db"))
        qc = QueryCache(st)
        pid = qc.harvest("深圳有多少订单", "excel_import", SQL,
                         verified=True, creator="u1",
                         data_version=v1, scope="cs")
        check("首次沉淀成功", pid is not None, "pid=%s" % pid)

        pat, how = qc.lookup("深圳有多少订单", "excel_import",
                             scope="cs", catalog_dir=os.path.join(tmp, "catalog"))
        check("同版本同角色命中", pat is not None, "how=%s" % how)

        pat2, _ = qc.lookup("深圳有多少订单", "excel_import",
                            scope="analyst", catalog_dir=os.path.join(tmp, "catalog"))
        check("同版本不同角色不命中", pat2 is None, "误命中=%s" % (pat2 or {}).get("question"))

        # 只 touch 不改内容：版本不应变化（2026-11-26 P0-3c 内容水位）
        _st = os.stat(idx)
        os.utime(idx, (_st.st_atime, _st.st_mtime + 10))
        check("只 touch 不改内容版本不变",
              data_version(os.path.join(tmp, "catalog"), "excel_import") == v1)

        # 数据重导：改 _index.json 内容
        open(idx, "w", encoding="utf-8").write('{"tables":[{"name":"a","rows":999}]}')
        v2 = data_version(os.path.join(tmp, "catalog"), "excel_import")
        check("内容变化后版本已变化", v1 != v2, "%s -> %s" % (v1, v2))

        pat3, _ = qc.lookup("深圳有多少订单", "excel_import",
                            scope="cs", catalog_dir=os.path.join(tmp, "catalog"))
        check("版本变化后不命中", pat3 is None, "误命中=%s" % (pat3 or {}).get("question"))

        # 重新沉淀应更新旧行，而不是因唯一索引丢掉
        pid2 = qc.harvest("深圳有多少订单", "excel_import", SQL,
                          verified=True, creator="u1",
                          data_version=v2, scope="cs")
        check("重新沉淀返回同一 pattern（更新而非新建）", pid2 == pid,
              "旧=%s 新=%s" % (pid, pid2))
        pat4, _ = qc.lookup("深圳有多少订单", "excel_import",
                            scope="cs", catalog_dir=os.path.join(tmp, "catalog"))
        check("更新后新版本命中", pat4 is not None)
        check("沉淀行版本已刷新",
              (pat4 or {}).get("data_version") == v2,
              (pat4 or {}).get("data_version"))

        # 同版本同角色再沉淀一次 = 去重，返回已有 id（不新增行）
        pid3 = qc.harvest("深圳有多少订单", "excel_import", SQL,
                          verified=True, creator="u1",
                          data_version=v2, scope="cs")
        check("重复沉淀复用同一行", pid3 == pid, "旧=%s 新=%s" % (pid, pid3))
        check("重复沉淀没有新增行",
              len(st.list_query_patterns(db="excel_import", include_stale=True)) == 1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-44s %s" % ("OK" if ok else "FAIL", name, detail))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
