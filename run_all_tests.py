# -*- coding: utf-8 -*-
"""一键跑全部用例，输出一张汇总表。

分组（按依赖从轻到重）：
  offline  不连数据库、不调 LLM —— 改完代码先跑这个，秒级
  db       连 MySQL —— 验证口径与 SQL 真能跑
  llm      调云端模型 —— 端到端验收，耗时且有费用

跑法：
    python run_all_tests.py                  # 只跑 offline
    python run_all_tests.py --db             # offline + db
    python run_all_tests.py --all            # 全跑
    python run_all_tests.py --only selftest_metrics
    python run_all_tests.py --all --json results/test_report.json

判定：子进程退出码非 0，或输出里出现以 FAIL 开头的行，即视为该套失败。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

# Windows 上标准输出可能是 cp1252/cp936，打印中文会直接 UnicodeEncodeError。
# 这里强制把 stdio 切成 UTF-8，父进程和子进程都要管（子进程见 _env）。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001  老版本 Python / 非文本流
        pass

ROOT = os.path.dirname(os.path.abspath(__file__))

# (模块名, 显示名, 分组)
SUITES = [
    ("platform_app.tests.selftest_cache_version", "缓存·数据版本与角色隔离", "offline"),
    ("platform_app.tests.selftest_cache_match", "缓存·三层匹配", "offline"),
    ("plugins.dml.tests.test_dml", "DML 写操作", "offline"),
    ("orchestrator.tests.test_registry", "插件注册表", "offline"),
    ("orchestrator.tests.test_router", "意图路由", "offline"),
    ("orchestrator.tests.test_dispatch", "进程内分发", "offline"),
    ("plugins.nl2s.semantics_lint", "语义配置对账 lint", "offline"),
    ("plugins.nl2s.tests.selftest_prompt", "prompt 拼装·主表必选", "offline"),

    ("plugins.nl2s.tests.selftest_selector", "选表", "db"),
    ("plugins.nl2s.tests.selftest_guard", "SQL 安全校验", "db"),
    ("plugins.nl2s.tests.selftest_metrics", "指标语义层", "db"),
    ("plugins.nl2s.tests.eval_metrics_200", "200 题评测", "db"),

    ("plugins.nl2s.tests.acceptance", "契约验收 4 项", "llm"),
    ("plugins.nl2s.tests.eval_e2e", "端到端 12 题", "llm"),
]


def _env():
    e = dict(os.environ)
    e["PYTHONIOENCODING"] = "utf-8"
    e["PYTHONUTF8"] = "1"
    return e


def run_suite(mod, label, timeout_s=900):
    t0 = time.time()
    try:
        p = subprocess.run([sys.executable, "-m", mod], cwd=ROOT,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=timeout_s, env=_env())
        out = p.stdout.decode("utf-8", "replace")
        rc = p.returncode
        note = ""
    except subprocess.TimeoutExpired as ex:
        out = (ex.stdout or b"").decode("utf-8", "replace")
        rc, note = -9, "超时 %ds" % timeout_s
    dur = round(time.time() - t0, 1)

    fails = [l for l in out.splitlines() if l.strip().startswith("FAIL")]
    # 只统计套件自带的计数行，避免把 traceback 里的 FAIL 也算进来
    count_line = ""
    for l in out.splitlines():
        s = l.strip()
        if (s.startswith("用例") or s.startswith("失败合计") or "Ran " in s
                or "tests," in s or s.startswith("全部通过")
                or ("率" in s and "%" in s)):
            count_line = s
    ok = (rc == 0 and not fails)

    # eval_e2e 自己的门槛是「12 题里过 8 题即 exit 0」，太宽松，这里收紧为全过
    m = re.search(r"执行成功:\s*(\d+)/(\d+)", out)
    if m:
        succ, n = int(m.group(1)), int(m.group(2))
        ok = ok and succ == n
        count_line = "执行成功 %d/%d" % (succ, n)
    # 口径符合率单独看：SQL 能跑 ≠ 答对
    m2 = re.search(r"口径符合:\s*(\d+)/(\d+)", out)
    if m2:
        g, gn = int(m2.group(1)), int(m2.group(2))
        ok = ok and g == gn
        count_line += "  口径 %d/%d" % (g, gn)

    # numpy/pandas 的 ABI 告警也会打印 Traceback（实测 pandas 仍能正常 import），
    # 所以不能一见 Traceback 就判失败；真崩溃由 rc != 0 兜住，
    # 套件内部吞异常的情况由各自的门槛行（如"执行成功 x/y"）兜住。
    if "Traceback (most recent call last)" in out and count_line:
        count_line += "  [含告警栈]"

    return {"module": mod, "label": label, "ok": ok, "rc": rc,
            "seconds": dur, "fail_count": len(fails), "fails": fails[:8],
            "count_line": count_line, "note": note, "output": out}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", action="store_true", help="含数据库用例")
    ap.add_argument("--llm", action="store_true", help="含调模型的端到端用例")
    ap.add_argument("--all", action="store_true", help="全跑")
    ap.add_argument("--only", default="", help="只跑名字含该子串的套件")
    ap.add_argument("--json", default="", help="把结果写成 JSON")
    a = ap.parse_args()

    groups = {"offline"}
    if a.all or a.db or a.llm:
        groups.add("db")
    if a.all or a.llm:
        groups.add("llm")

    todo = [s for s in SUITES
            if s[2] in groups and (not a.only or a.only in s[0])]

    # 解释器预检：项目依赖装在 Anaconda 里，WorkBuddy 自带的 python 只有一个 pip。
    # 用错解释器时，db/llm 组会全军覆没且报「未配置 LLM_API_KEY」这种误导性错误。
    try:
        import sqlalchemy  # noqa: F401
        has_sa = True
    except ImportError:
        has_sa = False
    if not has_sa and groups & {"db", "llm"}:
        print("⚠ 当前解释器没装 sqlalchemy：%s" % sys.executable)
        print("  数据库/模型用例会全部失败。换一个装了依赖的解释器，例如：")
        print(r"  D:\Anaconda\python.exe run_all_tests.py --all")
        print("-" * 74)

    print("=" * 74)
    print("全量用例  分组=%s  套件=%d" % ("+".join(sorted(groups)), len(todo)))
    print("=" * 74)

    rows = []
    for mod, label, grp in todo:
        print("-> %-28s %s ..." % (label, mod), end="", flush=True)
        r = run_suite(mod, label)
        rows.append(r)
        print("\r%-2s %-28s %-6.1fs %s" % (
            "OK" if r["ok"] else "XX", label, r["seconds"],
            r["count_line"] or ("rc=%d" % r["rc"])))
        if not r["ok"]:
            tail = r["output"].strip().splitlines()[-18:]
            for l in tail:
                print("     " + l)
            if r["note"]:
                print("     " + r["note"])

    bad = [r for r in rows if not r["ok"]]
    print("-" * 74)
    print("套件 %d  通过 %d  失败 %d" % (len(rows), len(rows) - len(bad), len(bad)))
    if bad:
        print("失败清单：")
        for r in bad:
            print("  · %-28s %s" % (r["label"], r["count_line"] or r["note"]))

    if a.json:
        path = a.json if os.path.isabs(a.json) else os.path.join(ROOT, a.json)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "groups": sorted(groups),
                       "suites": [{k: v for k, v in r.items() if k != "output"}
                                  for r in rows]}, f, ensure_ascii=False, indent=1)
        print("报告：%s" % path)

    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
