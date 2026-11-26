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
    python run_all_tests.py --python D:/Anaconda/python.exe   # 指定解释器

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
    ("platform_app.tests.selftest_gate_persist", "确认闸门·落库与幂等", "offline"),
    ("platform_app.tests.selftest_stats", "运营看板·口径与成本", "offline"),
    ("platform_app.tests.test_learning_turn", "自学习·纠错主链路", "offline"),
    ("platform_app.tests.test_cache_admission", "缓存频次准入·归一化计数管线", "offline"),
    ("platform_app.tests.test_family_fix_rollback", "自学习·整族修复与回退", "offline"),
    ("platform_app.tests.test_card_withdraw", "自学习·撤回知识卡", "offline"),
    ("platform_app.tests.test_session_title", "会话标题·首条查询自动命名", "offline"),
    # 2026-11-24：这两份此前没进回归（"测试不在网里 = 等于没测"）。
    ("platform_app.tests.test_context_hint", "会话背景·非追问的轻量上文", "offline"),
    ("platform_app.tests.test_context_window", "会话窗口·锚点/摘要/预算", "offline"),
    ("platform_app.tests.selftest_import_paths", "Excel 导入·路径与文件名边界", "offline"),
    ("plugins.dml.tests.test_dml", "DML 写操作", "offline"),
    ("orchestrator.tests.test_registry", "插件注册表", "offline"),
    ("orchestrator.tests.test_contract_conformance", "契约一致性（CLI/预算/分层）", "offline"),
    ("orchestrator.tests.test_router", "意图路由", "offline"),
    # 2026-11-23：这个套件此前没注册，里面一条用例红了很久没人看见
    # （「导入后有多少行」被路由成 e2s 真导入）。测试不在网里 = 等于没测。
    ("orchestrator.tests.test_route_rules", "规则前置路由·误判边界", "offline"),
    ("orchestrator.tests.test_context_hint", "轻量会话背景", "offline"),
    ("orchestrator.tests.test_dispatch", "进程内分发", "offline"),
    ("orchestrator.tests.test_tool_visibility", "工具清单·哪些插件给模型看", "offline"),
    ("orchestrator.tests.test_llm_breaker", "LLM 熔断与降级", "offline"),
    ("orchestrator.tests.test_llm_payload", "LLM 请求体·官方/网关分流", "offline"),
    ("orchestrator.tests.test_degraded", "降级模式·零 LLM 兜底", "offline"),
    ("orchestrator.tests.test_agent_loop", "工具循环·预算与失败传递", "offline"),
    ("plugins.nl2s.semantics_lint", "语义配置对账 lint", "offline"),
    ("plugins.nl2s.tests.selftest_prompt", "prompt 拼装·主表必选", "offline"),
    ("plugins.nl2s.tests.selftest_schema_rag", "表结构知识RAG·六段式+重叠切块", "offline"),
    ("plugins.nl2s.tests.selftest_faq", "FAQ+RAG 口径知识层", "offline"),
    ("plugins.nl2s.tests.selftest_empty_repair", "空结果修复回路", "offline"),
    ("plugins.nl2s.tests.selftest_columns", "执行前校验·表名/别名/列名", "offline"),
    ("plugins.nl2s.tests.selftest_eval_compare", "评测器·结果比对口径", "offline"),
    # 2026-11-24：题集无歧义自检。评测门禁自己错了比没有门禁更糟——
    # 旧 22 题里 14 题存在"另一种合理写法得到不同结果"，模型照红线加状态过滤反被判错。
    # 该套件连库断言：每题 gold 与 alt 必须得到完全相同的结果集。
    ("plugins.nl2s.tests.selftest_gold_unambiguous", "评测题集·口径无歧义", "db"),
    ("plugins.kb.tests.selftest_kb", "知识库插件", "offline"),
    ("plugins.e2s.tests.test_rules", "规则生成与双重复核", "offline"),
    ("tests.unit.test_schema_store", "schema 知识块存储", "offline"),
    ("tests.unit.test_redlines", "业务红线固定注入", "offline"),
    # 2026-11-24：结果渲染与 Excel 导出。截断声明必须只有一个来源——
    # 曾经渲染层写死 50 行、调用方又说"仅展示前 100 行"，同一条回答里打架。
    ("tests.unit.test_render_export", "结果渲染·截断声明与导出", "offline"),
    ("tests.unit.test_selector_recall", "选表·事实表召回/主表判定", "offline"),
    # 2026-11-24：主表仲裁（规则判不准时单跳 LLM 判主体）——门控/解析/缓存全离线。
    ("tests.unit.test_primary_arbiter", "主表仲裁·门控/解析/缓存", "offline"),
    # 2026-11-24：候选重调（按"问题需要哪些列"剪维表/断链表）——只钉安全不变式。
    ("tests.unit.test_repick", "候选重调·剪枝安全不变式", "offline"),
    # 2026-11-23：拿平台缓存里的真实问法量选表召回（Top1/Top3/全覆盖）。
    # 手写题集只有十几条且偏简单（92.9%），真实问法只有 83.5%——用这个盯回归。
    ("plugins.nl2s.tests.eval_selection_recall", "选表召回·真实问法", "offline"),
    # 2026-11-24：在未参与调参的 fresh 批次上对照"基线 vs 交易动词规则"，
    # 零 LLM；只打印候选集 GT 命中/噪声，不回退即通过。
    ("plugins.nl2s.tests.eval_fresh_selection", "选表泛化·fresh 批次对照", "offline"),
    # 2026-11-24：RAG 补表通道开/关对照（85 题 + 两个 fresh 批次）。
    # 钉的是"补表不得把与主表不连通的表塞进候选"——噪声/断链指标会打印出来。
    ("plugins.nl2s.tests.eval_supplement_ab", "选表·RAG补表开/关对照", "offline"),
    ("tests.unit.test_metric_fanout", "指标·粒度 fanout 守卫", "offline"),
    ("tests.unit.test_metrics_source", "快路径·双源灰度", "offline"),
    ("tests.unit.test_rbac_role_dbs", "RBAC·库级权限配置", "offline"),
    ("tests.unit.test_sql_review", "问题↔SQL 对齐审查", "offline"),
    ("tests.unit.test_llm_payload_core", "LLM 稳定性·思考/温度/seed", "offline"),
    ("tests.unit.test_catalog_fresh", "catalog 新鲜度校验器", "offline"),
    ("tests.unit.test_stock_set", "库存绝对赋值·按名称+唯一性守卫", "offline"),
    ("tests.unit.test_eval_golden", "pass^k 评测器自测", "offline"),
    ("plugins.e2s.tests.test_protected_tables", "E2S 保护表·禁止静默 DROP", "offline"),
    ("plugins.e2s.tests.test_e2s_safety", "E2S dry_run·只读不写库", "offline"),
    ("plugins.e2s.tests.test_upsert", "E2S 增量更新·冲突/删除/结构语义", "offline"),
    ("plugins.e2s.tests.test_upsert_sql", "E2S upsert SQL 原语·UNIQUE/ON DUPLICATE", "offline"),
    ("plugins.e2s.tests.test_precision_and_key",
     "E2S 类型别名/主键归一/长 ID 精度", "offline"),
    ("platform_app.tests.test_learning_brute", "自学习暴力测试", "offline"),
    ("tests.unit.test_knowledge_rebuild", "知识库重建", "offline"),
    ("tests.team.test_platform_smoke", "团队验收·平台冒烟与知识库问答", "offline"),
    ("tests.team.test_cache_time", "团队验收·缓存时间隔离", "offline"),
    ("tests.team.test_login_simple", "团队验收·登录简化", "offline"),
    ("tests.team.test_cache_quality", "团队验收·缓存质量", "offline"),
    ("tests.team.test_transcript", "团队验收·会话记录", "offline"),
    ("tests.team.test_kb_rbac", "团队验收·知识库权限", "offline"),
    ("tests.team.test_kb_relevance", "团队验收·知识库相关度", "offline"),
    ("tests.team.test_kb_confirm", "团队验收·写确认卡片", "offline"),
    # 写操作的终态不能被"排版/记账失败"篡改：写成功了就必须显示成功。
    ("tests.team.test_confirm_terminal", "团队验收·写确认终态不可篡改", "offline"),
    # 模板不存在时必须直接拒绝，不能先弹「确认执行」再报错。
    ("tests.team.test_template_gate", "团队验收·写操作模板前置校验", "offline"),
    ("tests.team.test_gateway_contract", "团队验收·网关契约", "offline"),

    ("plugins.nl2s.tests.selftest_selector", "选表", "db"),
    ("plugins.nl2s.tests.selftest_guard", "SQL 安全校验", "db"),
    ("plugins.nl2s.tests.selftest_metrics", "指标语义层", "db"),
    ("plugins.nl2s.tests.test_metric_safety", "指标静默错误回归", "db"),
    # 2026-11-24：结果校验（0 LLM 的结构性判定）。纯 mock，不连库。
    ("plugins.nl2s.tests.test_verify", "结果校验·空结果归因/形状/维度", "offline"),
    # 2026-11-24：反射控制器——六道检查的信号仲裁（实证 > 事实 > 启发式）
    ("plugins.nl2s.tests.test_reflect", "反射控制器·信号仲裁", "offline"),
    # 2026-11-25：P0 循环写闸门四例（允许/拒绝/缺失/异常）。纯 mock，不连库。
    ("tests.team.test_loop_gate", "循环写闸门·四例", "offline"),
    # 2026-11-25：口径 Registry（单一读取入口 + 联合指纹）。只读数据文件。
    ("tests.unit.test_semantics_registry", "口径Registry·聚合与指纹", "offline"),
    # 2026-11-25：Golden 台账离线校验（10 道错题立案，不许编 SQL）。
    ("plugins.nl2s.tests.test_golden_ledger", "Golden台账·离线校验", "offline"),
    # 2026-11-25：T0/T1 基线 schema（真跑落盘的 JSON）。
    ("tests.unit.test_t0t1_metrics", "T0/T1基线·schema", "offline"),
    # 2026-11-25：token 四类估算（决策/生成/总结/窗口）。
    ("tests.unit.test_token_calibration", "token·四类估算", "offline"),
    # 2026-11-25：发布门禁——语义版本/权限范围/行级过滤/数据水位。
    ("tests.unit.test_release_gate", "发布门禁·四项", "offline"),
    # 2026-11-25：8 道错题口径修复（FAQ 条目已落地；LLM 生成效果待测）。
    ("tests.unit.test_caliber_fixes", "错题口径修复·落库校验", "offline"),
    # 2026-11-25：e2s 数据水位线 _batch_id/_synced_at + 批次一致性对账。
    ("plugins.e2s.tests.test_watermark", "e2s 水位线·批次对账", "offline"),
    # 2026-11-25：评测隔离——仲裁缓存 bypass/逐题 sql_source/重复运行落盘。
    ("tests.unit.test_eval_isolation", "评测隔离·缓存旁路", "offline"),
    ("tests.unit.test_agent_eval", "agent评测集·120题完整性", "offline"),
    ("plugins.nl2s.tests.eval_metrics_200", "200 题评测", "db"),
    ("plugins.nl2s.tests.t27_fastpath_compare", "T27·快路径registry对照", "db"),
    ("plugins.nl2s.catalog_fresh", "catalog 与真实库一致性", "db"),
    # 2026-11-24：同一口径在 semantics / FAQ / 词条表里有多份手写副本，
    # 这个用例把"值集合不一致"摆出来（只报不修）。
    ("plugins.nl2s.consistency", "口径一致性·副本对账", "db"),
    ("platform_app.tests.selftest_sql_disclosure", "SQL 透出（对话/审计排错）", "db"),
    ("platform_app.tests.selftest_dbs_endpoint", "库选择器·扫描真实数据库", "db"),
    ("tests.team.test_stock_flow_api", "团队验收·库存事件流", "db"),
    ("tests.team.test_nl2s_semantics", "团队验收·nl2s 语义回归", "db"),
    ("tests.team.test_platform_p0_fixes", "团队验收·平台P0修复回归", "db"),
    ("tests.team.test_import_upload", "团队验收·Excel 导入全链路", "db"),

    ("plugins.nl2s.tests.acceptance", "契约验收 4 项", "llm"),
    ("plugins.nl2s.tests.eval_e2e", "端到端 12 题", "llm"),
    ("plugins.nl2s.tests.eval_nl2s_accuracy", "自由 NL2SQL 执行准确率（题集见脚本）", "llm"),
    # 2026-11-24：难题集（口径写清但需多表 JOIN/窗口/嵌套聚合）。
    # 基础题集已 100% 饱和，这套才有区分度；当前 83.3%，模型仍会错。
    ("plugins.nl2s.tests.eval_nl2s_hard", "复杂 NL2SQL 执行准确率（难题集）", "llm"),
    # 2026-11-24：verify → re-plan 闭环（结果被判不可信时重新规划一次）。
    # 固定喂一条"少了 parent_id 层"的错 SQL，验证能不能改对——不依赖模型随机性。
    ("plugins.nl2s.tests.eval_replan", "结果不可信时重新规划", "llm"),
]


def _env():
    e = dict(os.environ)
    e["PYTHONIOENCODING"] = "utf-8"
    e["PYTHONUTF8"] = "1"
    return e


def run_suite(mod, label, timeout_s=900, python=None):
    t0 = time.time()
    try:
        p = subprocess.run([python or sys.executable, "-m", mod], cwd=ROOT,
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

    # eval_e2e 自己的门槛是「12 题里过 8 题即 exit 0」，太宽松，这里收紧为全过。
    # **只对 eval_e2e 生效**：像 eval_nl2s_accuracy 这类套件自带门槛与退出码
    # （执行失败已计入准确率，门槛 90%），它打印的"执行成功"只是信息行，
    # 不能被这里二次解释成"必须 100%"，否则两套口径互相打架。
    if mod.endswith("eval_e2e"):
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


def _pick_python(requested=""):
    """决定用哪个解释器跑子进程（审计 P2 #17）。

    优先级：--python 显式指定 > 当前解释器（装了 sqlalchemy）> 项目 venv。
    以前固定用 sys.executable，在只有 pip 的精简解释器里，DML 套件会因
    缺 sqlalchemy 假失败——不是代码错，是解释器选错，报告却写「7/8 通过」。
    """
    if requested:
        return os.path.abspath(requested)

    try:
        import sqlalchemy  # noqa: F401
        return sys.executable          # 当前解释器依赖齐全，直接用
    except ImportError:
        pass

    # 自动发现项目 venv（excel2mysql/.venv，与 agent-plugins 平级）
    cand = [os.path.join(ROOT, "..", "excel2mysql", ".venv",
                         "Scripts" if os.name == "nt" else "bin", "python.exe"
                         if os.name == "nt" else "python"),
            os.path.join(ROOT, ".venv",
                         "Scripts" if os.name == "nt" else "bin",
                         "python.exe" if os.name == "nt" else "python")]
    for p in cand:
        p = os.path.normpath(p)
        if os.path.isfile(p):
            return p
    return sys.executable               # 都没有就用当前，让报错说话


_RESIDUE_PREFIX = ("learn_brute_", "kb_test_", "team_kb_", "team_platform_",
                   "team_cache_", "cache_", "cachever_", "stats_",
                   "gatepersist_", "selftest_", "e2s_fill_", "kc_")


def _clean_residue():
    """清掉测试中断留下的临时目录（正常结束各 fixture 会自己清）。

    只删 ROOT 下命中已知前缀、且不含任何 .py 的目录——避免误删源码。
    2026-11-21：本机 tempfile.gettempdir() 退化时单测曾把 225 个目录撒在仓库根；
    fixture 已统一迁移（tests/tmp_utils.py），这里只是最后一道兜底。
    """
    removed = 0
    try:
        for name in os.listdir(ROOT):
            p = os.path.join(ROOT, name)
            if not (os.path.isdir(p) and name.startswith(_RESIDUE_PREFIX)):
                continue
            has_py = any(f.endswith(".py")
                         for _r, _d, fs in os.walk(p) for f in fs)
            if has_py:
                continue
            try:
                import shutil
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
            except OSError:
                pass
    except OSError:
        pass
    if removed:
        print("清理测试残留目录 %d 个" % removed)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", action="store_true", help="含数据库用例")
    ap.add_argument("--llm", action="store_true", help="含调模型的端到端用例")
    ap.add_argument("--all", action="store_true", help="全跑")
    ap.add_argument("--only", default="", help="只跑名字含该子串的套件")
    ap.add_argument("--json", default="", help="把结果写成 JSON")
    ap.add_argument("--python", default="",
                    help="子进程用的解释器（缺依赖时自动回退到项目 venv）")
    a = ap.parse_args()

    py = _pick_python(a.python)

    groups = {"offline"}
    if a.all or a.db or a.llm:
        groups.add("db")
    if a.all or a.llm:
        groups.add("llm")

    todo = [s for s in SUITES
            if s[2] in groups and (not a.only or a.only in s[0])]
    if not todo:
        print("没有匹配的套件（--only=%r，分组=%s）；db 用例记得加 --db"
              % (a.only, "+".join(sorted(groups))))
        return 2

    # 解释器预检：换了自动挑选的 venv 会在这里如实说明。
    if py != sys.executable:
        print("ℹ 子进程解释器：%s" % py)
        print("-" * 74)

    print("=" * 74)
    print("全量用例  分组=%s  套件=%d" % ("+".join(sorted(groups)), len(todo)))
    print("=" * 74)

    rows = []
    for mod, label, grp in todo:
        print("-> %-28s %s ..." % (label, mod), end="", flush=True)
        r = run_suite(mod, label, python=py)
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

    # ---- 可追溯：每次回归都落 JSON + 一行台账（含 commit / 分组 / 失败清单）
    run_id = time.strftime("%Y%m%d-%H%M%S")
    path = a.json
    if not path:
        rundir = os.path.join(ROOT, "results", "runs")
        os.makedirs(rundir, exist_ok=True)
        path = os.path.join(rundir, "%s-regression.json" % run_id)
    elif not os.path.isabs(path):
        path = os.path.join(ROOT, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    commit = _git(["rev-parse", "--short", "HEAD"])
    dirty = bool(_git(["status", "--porcelain"]))
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"run_id": run_id,
                   "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                   "commit": commit, "dirty": dirty,
                   "argv": sys.argv[1:],
                   "groups": sorted(groups),
                   "suites": [{k: v for k, v in r.items() if k != "output"}
                              for r in rows]}, f, ensure_ascii=False, indent=1)
    print("报告：%s" % path)
    _append_ledger({
        "kind": "regression", "run_id": run_id,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "commit": commit, "dirty": dirty, "argv": sys.argv[1:],
        "groups": sorted(groups), "suites": len(rows),
        "passed": len(rows) - len(bad), "failed": len(bad),
        "failed_labels": [r["label"] for r in bad],
        "json": _rel(path),
    })

    _clean_residue()
    return 1 if bad else 0


def _git(args):
    """取 git 信息；仓库不可用/超时都不影响测试本身。"""
    try:
        out = subprocess.check_output(["git"] + list(args), cwd=ROOT,
                                      stderr=subprocess.DEVNULL, timeout=5)
        return out.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def _rel(path):
    try:
        return os.path.relpath(path, ROOT).replace("\\", "/")
    except ValueError:
        return path


def _append_ledger(rec):
    """追加一行到 results/test_runs.jsonl（JSONL 便于 grep / 后续入库）。"""
    path = os.path.join(ROOT, "results", "test_runs.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    sys.exit(main())
