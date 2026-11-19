# -*- coding: utf-8 -*-
"""模板校验器：新增/修改模板时，先跑这个，把危险模板挡在运行前。

这是「后期按业务补模板」的安全网——模板写错了不能等到线上才发现。
"""
import json, os, re, sys

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("AGENT_ROOT") or os.path.dirname(os.path.dirname(_HERE))

ALLOWED_STMT = re.compile(r"^\s*UPDATE\s+", re.I)
FORBIDDEN = re.compile(
    r"\b(INSERT|DELETE|DROP|TRUNCATE|ALTER|CREATE|GRANT|REVOKE|REPLACE|LOAD_FILE)\b", re.I)


def lint_template(name, spec):
    """返回 (errors, warnings)。errors 非空则该模板不可用。"""
    errs, warns = [], []
    sql = spec.get("sql") or ""
    params = spec.get("params") or {}
    guard = spec.get("guard") or {}

    # 1 语句类型
    if not ALLOWED_STMT.match(sql):
        errs.append("只允许 UPDATE 语句")
    m = FORBIDDEN.search(sql)
    if m:
        errs.append("含禁止关键字 %s" % m.group(1))

    # 2 占位符白名单：只允许 {db}
    body = sql.replace("{db}", "")
    if "{" in body or "}" in body:
        errs.append("只允许 {db} 占位符，发现其他 {}")
    if "{db}" not in sql:
        errs.append("缺少 {db} 占位符（无法定位库）")

    # 3 WHERE 必须存在
    if not re.search(r"\bWHERE\b", sql, re.I):
        errs.append("缺少 WHERE —— 会全表更新")
    else:
        where = re.split(r"\bWHERE\b", sql, flags=re.I)[-1]
        # 4 乐观锁
        if guard.get("require_state_check"):
            if not re.search(r":expect_\w+", where):
                errs.append("guard 要求乐观锁，但 WHERE 缺 :expect_* 条件")
        else:
            warns.append("未启用 require_state_check（无并发保护）")
        # 5 绑定参数必须都在 SQL 里出现
        for p in params:
            if (":" + p) not in sql:
                errs.append("参数 %s 在 SQL 中未使用" % p)

    # 6 SQL 里的 :param 必须都已声明
    used = set(re.findall(r":([A-Za-z_][A-Za-z0-9_]*)", sql))
    for u in used:
        if u not in params:
            errs.append("SQL 使用了未声明的参数 :%s" % u)

    # 7 SET 里的字段不能来自 where 角色参数
    set_part = sql
    mm = re.split(r"\bWHERE\b", sql, flags=re.I)
    if len(mm) > 1:
        set_part = mm[0]
    for p, d in params.items():
        d = d or {}
        if d.get("where") and (":" + p) in set_part:
            errs.append("乐观锁参数 %s 出现在 SET 里，应只在 WHERE" % p)

    # 8 expect_affected 必须声明
    if not guard.get("expect_affected"):
        warns.append("未声明 expect_affected，无法检测影响行数异常")

    return errs, warns


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        ROOT, "plugins", "dml", "registries", "tasks.json")
    reg = json.load(open(path, encoding="utf-8"))
    tasks = reg.get("tasks") or {}
    print("检查 %s" % path)
    print("模板数: %d\n" % len(tasks))
    bad = 0
    for name, spec in sorted(tasks.items()):
        errs, warns = lint_template(name, spec)
        if errs:
            bad += 1
            print("[FAIL] %s (%s)" % (name, spec.get("zh", "")))
            for e in errs:
                print("   ERR  %s" % e)
        else:
            print("[ OK ] %s (%s)" % (name, spec.get("zh", "")))
        for w in warns:
            print("   WARN %s" % w)
    print()
    if bad:
        print("有 %d 个模板不合格" % bad)
        return 1
    print("全部模板合格")
    return 0


if __name__ == "__main__":
    sys.exit(main())