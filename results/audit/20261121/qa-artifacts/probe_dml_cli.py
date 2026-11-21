# -*- coding: utf-8 -*-
"""QA 辅助：dml CLI 预演契约探测（乐观锁 / 未知模板 / 注入文本），不写库。"""
import json
import os
import subprocess
import sys

ROOT = os.getcwd()
PY = sys.executable
OUT = os.path.join(ROOT, "results", "audit", "20261121", "qa-artifacts")


def run(args):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    p = subprocess.run([PY, "-m"] + args, cwd=ROOT, capture_output=True,
                       env=env, timeout=120)
    out = p.stdout.decode("utf-8", "replace").strip()
    try:
        js = json.loads(out) if out else None
    except Exception:  # noqa: BLE001
        js = None
    return {"rc": p.returncode, "json": js, "stderr": p.stderr.decode("utf-8", "replace")[-400:]}


CASES = {
    "E13_optimistic_lock": [
        "plugins.dml.cli", "run", "--params",
        '{"db":"excel_import","task":"order_ship","params":'
        '{"order_id":3001,"to_status":"shipped","expect_status":"paid"}}'],
    "E14_unknown_task": [
        "plugins.dml.cli", "run", "--params",
        '{"db":"excel_import","task":"no_such_task","params":{}}'],
    "E15_injection_remark": [
        "plugins.dml.cli", "run", "--params",
        '{"db":"excel_import","task":"order_remark_append","params":'
        '{"order_id":3001,"remark":"\'; DROP TABLE 04_fact_order; --"}}'],
}

out = {}
for k, args in CASES.items():
    r = run(args)
    out[k] = r
    print("[%s] rc=%s" % (k, r["rc"]))
    print("  json:", json.dumps(r["json"], ensure_ascii=False)[:600])

# 注入后确认表完好、行数不变
sys.path.insert(0, ROOT)
from plugins.nl2s import db as ro  # noqa: E402
rows, cols, err = ro.execute("SELECT COUNT(*) AS c FROM 04_fact_order", "excel_import", 5)
out["table_after_injection"] = {"rows": [dict(x) for x in (rows or [])], "err": err}
print("表完好核对:", rows, err)

with open(os.path.join(OUT, "dml_cli_probe.json"), "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=1, default=str)
print("saved dml_cli_probe.json")
