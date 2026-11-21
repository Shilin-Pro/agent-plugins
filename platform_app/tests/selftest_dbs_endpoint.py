# -*- coding: utf-8 -*-
"""回归：/api/dbs 库选择器数据源改为扫描 MySQL 真实库。

背景（2026-11-19 用户反馈「自动识别太鸡肋」）：旧实现按「每库一个子目录」
读 CATALOG_DIR，但 catalog 实际是每库一个 .json 文件（见 metrics.list_dbs），
接口永远返回空列表，前端下拉框只剩「自动识别」，用户选不了库、只能改问法
带库名（截图实证：问「各产品库存」被自动识别猜成不存在的 product_inventory）。

改动后语义：
  - 主数据源 = SHOW DATABASES（排除系统库），服务器上有什么就列什么；
  - configured 标注 catalog 语义层是否已配置（未配置的库选了也查不了）；
  - RBAC 过滤生效（与缓存快路径同款检查，审计 C5）；
  - MySQL 连不上时降级为 catalog 配置列表。

需要真实 MySQL（只读 SHOW DATABASES）→ 归入 db 组。
跑法：python -m platform_app.tests.selftest_dbs_endpoint
协议：失败打印 FAIL 开头行 + 退出码 1（run_all_tests 兼容）。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

from plugins.nl2s import api as nlapi          # noqa: E402
from plugins.nl2s import db as nldb            # noqa: E402
from plugins.nl2s import metrics as metricmod  # noqa: E402
import platform_app.rbac as rbacmod            # noqa: E402
import plugins.nl2s.api as nlapi_mod           # noqa: E402
from platform_app.server import _dbs_payload, DEFAULT_DB  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name
          + (("  | " + str(detail)[:120]) if detail else ""))


def main():
    # ---- 1. 扫描 MySQL 真实库 ----
    live = nlapi.list_databases()
    check("扫描 MySQL 返回非空", bool(live), "live=%s" % (live[:8],))
    check("包含业务库 excel_import", "excel_import" in live)
    sys_hits = [d for d in live if d in nldb.SYSTEM_DBS]
    check("系统库已排除", not sys_hits, str(sys_hits))
    check("结果有序", live == sorted(live))

    # ---- 2. catalog 配置列表（configured 标注的依据）----
    cfg = metricmod.list_dbs()
    check("catalog 配置含 excel_import", "excel_import" in cfg)
    check("catalog 模板文件不算库", not [d for d in cfg if d.startswith("_")],
          str(cfg))

    # ---- 3. payload（boss = 全权限）----
    p = _dbs_payload("boss")
    check("payload.ok", p.get("ok") is True)
    check("payload.dbs 含 excel_import", "excel_import" in (p.get("dbs") or []))
    item = [x for x in (p.get("items") or []) if x["name"] == "excel_import"]
    check("excel_import configured=True",
          bool(item) and item[0]["configured"] is True, str(item))
    check("excel_import queryable=True（查询账号能看到）",
          bool(item) and item[0]["queryable"] is True, str(item))
    check("payload 不再标记 degraded", p.get("degraded") is False,
          p.get("degraded"))
    check("payload.default = DEFAULT_DB", p.get("default") == DEFAULT_DB,
          "default=%s" % p.get("default"))
    check("系统库不混入 payload",
          not [d for d in (p.get("dbs") or []) if d in nldb.SYSTEM_DBS])

    # ---- 4. RBAC 库级过滤（只允许 excel_import 的角色）----
    old = rbacmod.ROLE_DBS
    rbacmod.ROLE_DBS = {"cs": {"excel_import"}}
    try:
        p2 = _dbs_payload("cs")
        leaked = [d for d in (p2.get("dbs") or []) if d != "excel_import"]
        check("RBAC 过滤生效", "excel_import" in (p2.get("dbs") or [])
              and not leaked, "leaked=%s" % leaked)
    finally:
        rbacmod.ROLE_DBS = old

    # ---- 5. MySQL 不可达时：给出 catalog 清单，且全部标 queryable=False ----
    orig_ld = nlapi_mod.list_databases
    nlapi_mod.list_databases = lambda: []
    try:
        p3 = _dbs_payload("boss")
        names3 = set(p3.get("dbs") or [])
        check("降级时仍包含全部 catalog 配置库", set(cfg) <= names3,
              "缺=%s" % (set(cfg) - names3))
        check("降级时标记 degraded", p3.get("degraded") is True, p3.get("degraded"))
        check("降级时所有项 queryable=False",
              all(x["queryable"] is False for x in (p3.get("items") or [])))
        check("降级时 configured 仍按语义层标注",
              all((x["configured"] is True) for x in (p3.get("items") or [])
                  if x["name"] in cfg))
    finally:
        nlapi_mod.list_databases = orig_ld

    fails = [n for n, ok in RESULTS if not ok]
    print("=" * 60)
    print("用例 %d 条，失败 %d 条" % (len(RESULTS), len(fails)))
    if fails:
        for n in fails:
            print("FAIL 汇总: " + n)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
