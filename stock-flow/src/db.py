# -*- coding: utf-8 -*-
"""数据库连接与配置：复用 excel2mysql/.env，不引入新配置。"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROJECT = os.path.dirname(os.path.dirname(ROOT))          # agent-plugins
ENV_PATH = os.path.join(PROJECT, "excel2mysql", ".env")
SQL_PATH = os.path.join(ROOT, "sql", "01_schema.sql")

DB_NAME = os.environ.get("STOCK_FLOW_DB", "excel_import")


def load_env():
    cfg = {}
    if not os.path.isfile(ENV_PATH):
        raise RuntimeError("找不到配置：%s" % ENV_PATH)
    with open(ENV_PATH, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = re.match(r"\s*([A-Z_]+)\s*[=:]\s*(.+)", line)
            if m:
                cfg[m.group(1)] = m.group(2).strip().strip('"\'')
    return cfg


def get_engine(echo=False):
    import sqlalchemy
    c = load_env()
    from urllib.parse import quote_plus
    url = "mysql+pymysql://%s:%s@%s:%s/?charset=utf8mb4" % (
        quote_plus(c["MYSQL_USER"]), quote_plus(c["MYSQL_PASSWORD"]),
        c["MYSQL_HOST"], c["MYSQL_PORT"])
    return sqlalchemy.create_engine(url, pool_pre_ping=True, pool_recycle=300,
                                    pool_size=5, max_overflow=5, echo=echo)


def init_schema():
    """建表脚本执行（幂等）。"""
    eng = get_engine()
    sql = open(SQL_PATH, encoding="utf-8").read()
    # 按分号切，跳过空段和纯注释段
    stmts = [s.strip() for s in sql.split(";") if s.strip()
             and not all(l.strip().startswith("--") or not l.strip()
                         for l in s.strip().splitlines())]
    with eng.begin() as conn:
        for s in stmts:
            # 把库名补进去：脚本里用的是裸表名
            s2 = s.replace("`product_status_log`", "`%s`.`product_status_log`" % DB_NAME)
            s2 = s2.replace("`product_event_log`", "`%s`.`product_event_log`" % DB_NAME)
            s2 = s2.replace("`03_dim_product`", "`%s`.`03_dim_product`" % DB_NAME)
            s2 = s2.replace("`v_product_status_summary`", "`%s`.`v_product_status_summary`" % DB_NAME)
            s2 = s2.replace("`product_id_seq`", "`%s`.`product_id_seq`" % DB_NAME)
            # FROM `03_dim_product` 在视图里已被替换，GROUP BY 不受影响
            try:
                conn.exec_driver_sql(s2)
            except Exception as e:
                if "already exists" in str(e).lower():
                    continue
                raise
    print("OK: schema initialized in %s (%d statements)" % (DB_NAME, len(stmts)))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if "--init" in sys.argv:
        init_schema()
    else:
        print("usage: python db.py --init")
