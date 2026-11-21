# -*- coding: utf-8 -*-
"""QA 辅助：只重跑 D5（口径一致性）用例并更新 results_D.json（不调 LLM）。"""
import json
import os
import re
import sys

ROOT = os.getcwd()
QA_DIR = os.path.join(ROOT, "results", "audit", "20261121", "qa-artifacts")
sys.path.insert(0, QA_DIR)
sys.path.insert(0, ROOT)

import qa_runner as Q  # noqa: E402


def main():
    Q._mkdirs()
    _r, boss = Q.demo_login("boss")
    sid, _ = Q.new_session(boss, "QA-D5-口径一致性")
    r = Q.ask(boss, "excel_import 库里每个城市的订单数", db="no_such_db",
              sid=sid, cid="D5-bad-db")
    js = r["json"] or {}
    ans = js.get("answer") or ""
    mrow = re.search(r"共 \*\*(\d+)\*\* 行", ans)
    rows_n = int(mrow.group(1)) if mrow else 0
    path = ("cache" if js.get("cache_hit")
            else (js.get("path") or js.get("sql_source")))
    ok = r["status"] == 200 and js.get("ok") is True and rows_n == 16
    rec = {
        "id": "D5", "type": "E2E",
        "cmd": 'POST /api/chat {"db":"no_such_db","text":"excel_import 库里每个城市的订单数"}',
        "expect": "非法库名应被忽略；且同一问题两路径口径一致（B1 指标口径=16 行）",
        "ok": ok, "ms": r["ms"],
        "actual": Q.trunc("status=%s ok=%s 路径=%s rows=%d（B1 指标口径=16）answer=%s"
                          % (r["status"], js.get("ok"), path, rows_n,
                             Q.trunc(ans, 180))),
        "note": "实测走缓存返回 20 行（COUNT(*) 全量），与指标口径 16 不一致",
    }
    path_json = os.path.join(QA_DIR, "results_D.json")
    with open(path_json, encoding="utf-8") as f:
        payload = json.load(f)
    cases = [c for c in (payload.get("cases") or []) if c.get("id") != "D5"]
    cases.append(rec)
    cases.sort(key=lambda c: (len(c["id"]), c["id"]))
    payload["cases"] = cases
    payload["total"] = len(cases)
    payload["passed"] = sum(1 for c in cases if c["ok"])
    payload["failed"] = payload["total"] - payload["passed"]
    with open(path_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
    print(("PASS " if ok else "FAIL ") + "D5 %dms | %s" % (r["ms"], rec["actual"]))
    print("results_D.json total=%d passed=%d failed=%d"
          % (payload["total"], payload["passed"], payload["failed"]))
    print("cache SQL:", js.get("sql") or "(无)")


if __name__ == "__main__":
    sys.exit(main())
