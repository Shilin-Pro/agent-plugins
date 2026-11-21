# -*- coding: utf-8 -*-
"""QA 辅助：验证指标快路径在「问题里带库名」时的确定性命中情况（不调 LLM）。"""
import json
import os
import sys

sys.path.insert(0, os.getcwd())
from plugins.nl2s import metrics as m  # noqa: E402

QUESTIONS = [
    "每个城市的订单数",
    "excel_import 库里每个城市的订单数",
    "demo_aftersale 工单量",
    "工单量",
    "售后库的工单量",
]

out = {}
for q in QUESTIONS:
    cands = m.candidates(q)
    row = {"candidates": [{"db": c["db"], "metric": c["result"]["metric"],
                           "matched": c["result"].get("matched")} for c in cands]}
    if len(cands) == 1:
        ta = m.try_answer(q, cands[0]["db"])
        row["metric_exec"] = {"metric": (ta or {}).get("metric"),
                              "sql": (ta or {}).get("sql"),
                              "skip": (ta or {}).get("skip")}
    elif len(cands) > 1:
        row["metric_exec"] = "歧义，需用户澄清"
    else:
        # 展示为什么没命中：逐库 try_answer 的 skip 原因
        row["skip_reasons"] = {}
        for db in m.list_dbs():
            rr = m.try_answer(q, db)
            if rr is None:
                row["skip_reasons"][db] = "该库无语义层"
            else:
                row["skip_reasons"][db] = rr.get("skip") or ("命中 " + rr["metric"])
    out[q] = row
    print("[Q] %s" % q)
    print(json.dumps(row, ensure_ascii=False, indent=1))

with open("results/audit/20261121/qa-artifacts/metric_matching_probe.json", "w",
          encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=1)
print("saved metric_matching_probe.json")
