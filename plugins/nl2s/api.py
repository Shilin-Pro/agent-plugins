# -*- coding: utf-8 -*-
"""nl2s 的公开接口层：平台只准通过这里使用 nl2s 的能力。

为什么要这一层（审计 C3）
------------------------
`platform_app/server.py` 以前直接 `from plugins.nl2s import guard / db`，
依赖的是插件的**内部实现**。nl2s 一旦重命名/调整返回结构，平台侧的缓存快路径
就会静默崩——不是报错，是"缓存永远不命中"。

插件契约（manifest + 信封 + CLI）才是解耦边界，所以把平台真正需要的三件事
固化成 api：

    guard(sql, max_rows, db)        安全校验（带库白名单）
    execute(sql, db, max_rows)      只读执行
    guard_and_execute(...)          校验 + 执行，失败返回 (None, None, err)

第三个是缓存快路径要用的组合，避免平台自己拼一套"先 guard 再 execute"。
"""
from . import db as _db
from . import guard as _guard

DEFAULT_MAX_ROWS = 100


def guard(sql, max_rows=DEFAULT_MAX_ROWS, db=None, extra_dbs=None,
          allowed_tables=None):
    """校验 SQL。db 给定时，只允许访问这个库（防跨库读）。"""
    allowed = None
    if db:
        allowed = [db] + list(extra_dbs or [])
    return _guard.guard_sql(sql, max_rows, allowed_dbs=allowed,
                            allowed_tables=allowed_tables)


def execute(sql, db, max_rows=DEFAULT_MAX_ROWS):
    return _db.execute(sql, db, max_rows)


def guard_and_execute(sql, db, max_rows=DEFAULT_MAX_ROWS, extra_dbs=None):
    """返回 (rows, cols, error)。error 是字符串，调用方直接展示或记录。"""
    gsql, err = guard(sql, max_rows, db=db, extra_dbs=extra_dbs)
    if err:
        return None, None, err
    try:
        rows, cols, ex = execute(gsql, db, max_rows)
    except Exception as e:  # noqa: BLE001
        return None, None, "%s: %s" % (type(e).__name__, e)
    return rows, cols, ex


def extra_dbs():
    """允许跨库读的额外库（默认空）。配 NL2S_EXTRA_DBS=a;b。"""
    import os
    raw = (os.environ.get("NL2S_EXTRA_DBS")
           or _db._read_agent_env().get("NL2S_EXTRA_DBS") or "")
    return [x.strip() for x in raw.replace(",", ";").split(";") if x.strip()]


def list_databases():
    """服务器上真实存在的业务库（SHOW DATABASES，排除系统库）。

    给平台库选择器用。连不上/配置缺失返回 []，调用方自行降级。
    """
    return _db.list_databases()
