# -*- coding: utf-8 -*-
"""QA 汇总：合并 A-G 各阶段用例结果为 results_all.json，并打印统计。"""
import json
import os

ROOT = os.getcwd()
OUT = os.path.join(ROOT, "results", "audit", "20261121", "qa-artifacts")
PHASES = ["A", "B", "C", "D", "E", "F", "G"]

all_cases = []
for p in PHASES:
    path = os.path.join(OUT, "results_%s.json" % p)
    if not os.path.exists(path):
        print("缺少", path)
        continue
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    for c in payload.get("cases") or []:
        c["phase"] = p
        all_cases.append(c)

all_cases.sort(key=lambda c: (c["phase"], c["id"]))
total = len(all_cases)
passed = sum(1 for c in all_cases if c["ok"])
by_type = {}
for c in all_cases:
    t = c["type"]
    by_type.setdefault(t, [0, 0])
    by_type[t][1] += 1
    if c["ok"]:
        by_type[t][0] += 1
by_phase = {}
for c in all_cases:
    p = c["phase"]
    by_phase.setdefault(p, [0, 0])
    by_phase[p][1] += 1
    if c["ok"]:
        by_phase[p][0] += 1

payload = {"generated_at": json.dumps(
    __import__("time").strftime("%Y-%m-%d %H:%M:%S")),
    "total": total, "passed": passed, "failed": total - passed,
    "by_type": by_type, "by_phase": by_phase, "cases": all_cases}
with open(os.path.join(OUT, "results_all.json"), "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=1, default=str)

print("总计 %d 条，通过 %d，失败 %d" % (total, passed, total - passed))
print("按类型:")
for t, (ok, n) in sorted(by_type.items()):
    print("  %-3s %d/%d" % (t, ok, n))
print("按阶段:")
for p, (ok, n) in by_phase.items():
    print("  %s %d/%d" % (p, ok, n))
print("\n失败用例:")
for c in all_cases:
    if not c["ok"]:
        print("  %s [%s] %s" % (c["id"], c["type"], c["expect"]))
        print("      实际:", c["actual"][:300])
