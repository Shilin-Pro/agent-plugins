# -*- coding: utf-8 -*-
"""QA 收尾：把写确认验收中追加到 04_fact_order.order_id=3001 的备注还原。

只读取 excel2mysql/.env 的连接配置（在内存中使用，不打印任何口令），
还原后再次只读核对。dml 的 _dml_audit 审计留痕属设计内的 append-only，
不删除（报告里说明）。
"""
import json
import os
import sys

ROOT = os.getcwd()
PARENT_ENV = os.path.join(os.path.dirname(ROOT), "excel2mysql", ".env")
ORIGINAL_REMARK = "客户要求周末送货客户要求周末送货"
MARKER = "QA验收-周末送货"


def read_env(path):
    out = {}
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def main():
    # 优先用产品只读账号读；写还原用 MYSQL_*（导入账号）
    sys.path.insert(0, ROOT)
    from plugins.nl2s import db as ro
    rows, cols, err = ro.execute(
        "SELECT remark FROM 04_fact_order WHERE order_id=3001", "excel_import", 5)
    before = rows[0]["remark"] if rows else None
    print("还原前 remark =", json.dumps(before, ensure_ascii=False))

    env = read_env(PARENT_ENV)
    host = env.get("MYSQL_HOST") or "127.0.0.1"
    port = int(env.get("MYSQL_PORT") or 3306)
    user = env.get("MYSQL_USER") or ""
    pwd = env.get("MYSQL_PASSWORD") or ""
    if not user:
        print("未找到 MYSQL_USER，跳过自动还原（需人工还原）")
        return 1
    import pymysql
    conn = pymysql.connect(host=host, port=port, user=user, password=pwd,
                           database="excel_import", charset="utf8mb4",
                           autocommit=False)
    try:
        with conn.cursor() as cur:
            # 只在当前值仍是「原值 + 本次 QA 标记」时还原，避免误伤其他数据
            cur.execute(
                "UPDATE 04_fact_order SET remark=%s "
                "WHERE order_id=3001 AND remark=%s",
                (ORIGINAL_REMARK, ORIGINAL_REMARK + MARKER))
            affected = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    print("UPDATE affected =", affected)

    rows, cols, err = ro.execute(
        "SELECT remark FROM 04_fact_order WHERE order_id=3001", "excel_import", 5)
    after = rows[0]["remark"] if rows else None
    print("还原后 remark =", json.dumps(after, ensure_ascii=False))
    ok = (after == ORIGINAL_REMARK)
    print("REMARK_RESTORED =", ok)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
