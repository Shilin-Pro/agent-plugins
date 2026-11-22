# -*- coding: utf-8 -*-
"""回归：验证三条查询路径（指标/缓存/LLM）把 SQL 透出到 消息meta、返回、审计params。

背景：排错时需要知道"这句话到底生成了什么 SQL"。改动前 SQL 在三个地方丢失：
  - LLM 路径：envelope 是精简版，sql 被压成 "<str>"
  - 缓存路径：meta/返回/审计全都不带 SQL
  - 指标路径：meta 有但返回顶层与审计 params 没有
改动后统一透出 sql + sql_source(metric/cache/插件内路径)。

隔离：先建 tmp Store，替换 storemod.Store 后再 import server（server.py:46
模块级 STORE = storemod.Store(...) 会用替换后的工厂）——不碰真实平台库。
LLM 决策用 mock；指标/缓存路径打真实 MySQL（只读）→ 归入 db 组。

跑法：python -m platform_app.tests.selftest_sql_disclosure
协议：失败打印 FAIL 开头行 + 退出码 1（run_all_tests 兼容）。
"""
import json
import os
import shutil
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

from tests.tmp_utils import safe_tempdir  # noqa: E402
TMP = os.path.join(safe_tempdir(),
                   "sql_disclosure")  # 显式 dir，不依赖 gettempdir()（本机返回 cwd 的坑）
os.makedirs(TMP, exist_ok=True)

import platform_app.store as storemod  # noqa: E402

tmp_store = storemod.Store(os.path.join(TMP, "platform.db"))
storemod.Store = lambda path, *a, **k: tmp_store

import platform_app.server as server  # noqa: E402

server.CACHE = server.qcache.QueryCache(tmp_store)

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name
          + (("  | " + str(detail)[:120]) if detail else ""))


def _last_meta(sid, pred):
    msgs = tmp_store.list_messages(sid)
    for m in reversed(msgs):
        meta = m.get("meta") or {}
        if m.get("role") == "assistant" and pred(meta):
            return meta
    return {}


def _audit_params(action):
    rows = tmp_store.list_audit(20)
    for a in rows:
        if a.get("action") == action:
            p = a.get("params")
            if isinstance(p, str):
                try:
                    p = json.loads(p)
                except Exception:  # noqa: BLE001
                    p = {}
            return p or {}
    return {}


USER = {"id": "boss", "role": "boss"}


def main():
    sid = tmp_store.create_session("selftest-sql-disclosure", user_id="boss")
    try:
        # ---------- 路径 A：指标快路径（真实 MySQL 只读查询） ----------
        r = server.handle_chat(sid, "每个城市的销售额", user=USER,
                               picked_db="excel_import")
        if r.get("needs_clarify"):
            print("SKIP metric: 触发跨库歧义澄清，换语义层唯一指标库再测")
        else:
            check("metric 返回带 sql", bool(r.get("sql")), r.get("sql"))
            check("metric 返回 sql_source=metric",
                  r.get("sql_source") == "metric")
            meta = _last_meta(sid, lambda m: m.get("path") == "metric")
            check("metric 消息meta带sql", bool(meta.get("sql")), meta.get("sql"))
            ap = _audit_params("metric_answer")
            check("metric 审计params带sql", bool(ap.get("sql")), ap)

        # ---------- 路径 B：缓存命中路径（先 harvest 一条 pattern 再命中） ----------
        sql_c = ("SELECT receiver_city, COUNT(*) AS n FROM excel_import.04_fact_order "
                 "WHERE is_deleted=0 GROUP BY receiver_city ORDER BY n DESC LIMIT 5")
        q_c = "统计一下各城市的订单条数排行"
        pid = server.CACHE.harvest(
            q_c, "excel_import", sql_c, plugin="nl2s", verified=True,
            creator="boss",
            data_version=server.qcache.data_version(server.opaths.CATALOG_DIR,
                                                    "excel_import"),
            scope="boss")
        check("缓存 harvest 成功", pid is not None, pid)
        rc = server._try_cache(sid, q_c, None, USER, t0=time.time())
        check("cache 返回带 sql", bool(rc and rc.get("sql")), (rc or {}).get("sql"))
        check("cache 返回 sql_source=cache",
              (rc or {}).get("sql_source") == "cache")
        meta = _last_meta(sid, lambda m: m.get("cache_hit"))
        check("cache 消息meta带sql", bool(meta.get("sql")), meta.get("sql"))
        ap = _audit_params("cache_hit")
        check("cache 审计params带sql", bool(ap.get("sql")), ap)

        # ---------- 路径 C：LLM 全链路（mock orch.handle） ----------
        mock_res = {
            "decision": {"plugin": "nl2s",
                         "params": {"db": "excel_import",
                                    "question": "给我一行示例数据"}},
            "answer": "共 1 行（mock）",
            # envelope 是精简版：sql 被压成占位符 —— 模拟真实生产形态
            "envelope": {"ok": True, "data": {"sql": "<str>", "row_count": 1}},
            "raw_envelope": {"ok": True,
                             "data": {"rows": [[1]], "columns": ["n"],
                                      "sql": "SELECT 1 AS n", "path": "gen"}},
            "trace": None, "llm_hops": 2, "direct_render": True,
            "analysed": False,
        }
        server.orch = types.SimpleNamespace(handle=lambda *a, **k: mock_res)
        rl = server.handle_chat(sid, "给我一行示例数据", user=USER,
                                picked_db="excel_import")
        check("llm 返回带真sql(非<str>)", rl.get("sql") == "SELECT 1 AS n",
              rl.get("sql"))
        check("llm 返回 sql_source透传插件内path", rl.get("sql_source") == "gen",
              rl.get("sql_source"))
        meta = _last_meta(sid, lambda m: m.get("plugin") == "nl2s"
                          and not m.get("cache_hit") and not m.get("path"))
        check("llm 消息meta带sql", meta.get("sql") == "SELECT 1 AS n",
              meta.get("sql"))
        ap = _audit_params("read")
        check("llm 审计params带sql", ap.get("sql") == "SELECT 1 AS n", ap)
    finally:
        tmp_store.close()
        shutil.rmtree(TMP, ignore_errors=True)

    fails = [n for n, ok_ in RESULTS if not ok_]
    print("\n===== SQL 透出冒烟: %d/%d 通过 ====="
          % (len(RESULTS) - len(fails), len(RESULTS)))
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
