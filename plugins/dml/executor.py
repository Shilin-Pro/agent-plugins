# -*- coding: utf-8 -*-
"""固化写操作执行器 v1.1。

数据怎么注入表里？——**只通过 :param 绑定注入，SQL 字符串永不拼接用户值**。

一个模板 SQL 由四段拼成（全部在 tasks.json 里固化）：

    UPDATE {db}.表名
       SET 字段A = :新值, 字段B = CONCAT(COALESCE(字段B,""), :追加)
     WHERE 主键 = :定位参数 AND 状态列 = :预期状态 AND is_deleted = 0

  - {db}     库名，白名单校验后才替换
  - :xxx     绑定参数，驱动层转义，不会被当成 SQL
  - SET 的字段名固定，LLM 无法新增字段
  - WHERE 的「状态列 = :预期状态」就是乐观锁：状态被并发改过则影响 0 行，自动回滚
"""
import json
import os
import re
import sys
import time

from sqlalchemy import text

ALLOWED_STMT = re.compile(r"^\s*UPDATE\s+", re.I)
FORBIDDEN = re.compile(
    r"\b(INSERT|DELETE|DROP|TRUNCATE|ALTER|CREATE|GRANT|REVOKE|REPLACE)\b", re.I)


class _Rollback(Exception):
    """内部信号：主动回滚事务，不对外暴露。"""


class DmlError(Exception):
    def __init__(self, code, message, hint=""):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.hint = hint


def load_registry(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def list_tasks(reg):
    out = []
    for k, v in sorted(reg.get("tasks", {}).items()):
        ps = {}
        for p, d in (v.get("params") or {}).items():
            d = d or {}
            ps[p] = {"type": d.get("type"), "required": bool(d.get("required")),
                     "role": "where" if d.get("where") else ("set" if d.get("set") else "aux"),
                     "desc": d.get("desc")}
        out.append({"task": k, "zh": v.get("zh"), "summary": v.get("summary"),
                    "params": ps})
    return out


def _validate_params(spec, params):
    clean = {}
    for name, d in (spec.get("params") or {}).items():
        d = d or {}
        has = name in params and params[name] is not None
        if not has:
            if d.get("required") and not d.get("auto"):
                raise DmlError("BAD_PARAMS", "缺少必填参数: %s" % name, d.get("desc", ""))
            continue
        v = params[name]
        t = d.get("type", "string")
        if t == "integer":
            # 审计 P0 #4：int(3001.9)=3001、int(True)=1 会静默写错行。
            # 整数参数必须真的是整数：布尔、非整型浮点、带小数的字符串一律拒绝。
            if isinstance(v, bool):
                raise DmlError("BAD_PARAMS",
                               "参数 %s 必须是整数（不接受布尔值 %r）" % (name, v),
                               "传整数，例如 %s=3001" % name)
            if isinstance(v, float):
                if not v.is_integer():
                    raise DmlError("BAD_PARAMS",
                                   "参数 %s 必须是整数（不接受小数 %r）" % (name, v),
                                   "传整数，例如 %s=3001" % name)
                v = int(v)
            elif isinstance(v, int):
                pass
            else:
                s = str(v).strip()
                if not re.fullmatch(r"[+-]?\d+", s):
                    raise DmlError("BAD_PARAMS",
                                   "参数 %s 必须是整数（收到 %r）" % (name, v),
                                   "传整数，例如 %s=3001" % name)
                v = int(s)
        elif t == "number":
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise DmlError("BAD_PARAMS", "参数 %s 必须是数字" % name)
            if "min" in d and v < d["min"]:
                raise DmlError("BAD_PARAMS", "参数 %s 小于下限 %s" % (name, d["min"]))
            if "max" in d and v > d["max"]:
                raise DmlError("BAD_PARAMS", "参数 %s 大于上限 %s" % (name, d["max"]))
        else:
            v = str(v)
            if d.get("const") is not None and v != d["const"]:
                raise DmlError("BAD_PARAMS",
                               "参数 %s 只允许固定值 %r" % (name, d["const"]),
                               "该值由模板锁定，LLM 不能改")
            if d.get("enum") and v not in d["enum"]:
                raise DmlError("BAD_PARAMS",
                               "参数 %s 只允许 %s" % (name, "、".join(d["enum"])))
            ml = d.get("max_len")
            if ml and len(v) > ml:
                raise DmlError("BAD_PARAMS", "参数 %s 超长（%d > %d）" % (name, len(v), ml))
        clean[name] = v
    return clean


def _check_sql(sql, spec):
    if not ALLOWED_STMT.match(sql):
        raise DmlError("TEMPLATE_UNSAFE", "模板只允许 UPDATE", "检查 tasks.json")
    m = FORBIDDEN.search(sql)
    if m:
        raise DmlError("TEMPLATE_UNSAFE", "模板含禁止关键字: %s" % m.group(1), "检查 tasks.json")
    g = spec.get("guard") or {}
    if g.get("require_where") and not re.search(r"\bWHERE\b", sql, re.I):
        raise DmlError("TEMPLATE_UNSAFE", "模板缺少 WHERE，会全表更新",
                       "这是最危险的一类错误，必须修复模板")
    if g.get("require_state_check"):
        where = re.split(r"\bWHERE\b", sql, flags=re.I)[-1]
        # 乐观锁要求 WHERE 里出现 :expect_ 开头的绑定参数
        if not re.search(r":expect_\w+", where):
            raise DmlError("TEMPLATE_UNSAFE",
                           "WHERE 缺少 :expect_* 乐观锁条件",
                           "并发时会互相覆盖，必须补上预期状态")
    return True


def allowed_dbs():
    """DML_ALLOWED_DBS 配置的业务库白名单；未配置返回 None（保持向后兼容）。

    格式：分号或逗号分隔，例如 `excel_import;demo_aftersale`。
    默认空 = 不限制（老行为）；配置后只允许白名单内的库，
    防止 LLM 选错库把同名表写到别的业务库（审计 P0 #4）。
    """
    raw = (os.environ.get("DML_ALLOWED_DBS") or "").strip()
    if not raw:
        return None
    return [x.strip() for x in raw.replace(",", ";").split(";") if x.strip()]


def check_db_allowed(db):
    """库名白名单校验；配置了 DML_ALLOWED_DBS 才生效。"""
    allow = allowed_dbs()
    if allow is None:
        return True
    if db not in allow:
        raise DmlError(
            "BAD_PARAMS",
            "库 %r 不在允许清单内（DML_ALLOWED_DBS=%s）" % (db, ";".join(allow)),
            "只能操作白名单内的业务库；需要放开时改 DML_ALLOWED_DBS")
    return True


def _render(sql_tpl, db):
    body = sql_tpl.replace("{db}", "")
    if "{" in body or "}" in body:
        raise DmlError("TEMPLATE_UNSAFE", "模板只允许 {db} 占位符")
    if not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff]+", db or ""):
        raise DmlError("BAD_PARAMS", "非法库名: %r" % db)
    check_db_allowed(db)
    return sql_tpl.replace("{db}", db)


def _table_of(sql):
    m = re.search(r"UPDATE\s+`?[\w\u4e00-\u9fff]+`?\s*\.\s*`?([\w\u4e00-\u9fff]+)`?", sql, re.I)
    return m.group(1) if m else None


def _auto_params(spec, clean, note=""):
    """补齐 auto 参数（目前只有审计备注）。"""
    out = dict(clean)
    for name, d in (spec.get("params") or {}).items():
        d = d or {}
        if d.get("auto") and name not in out:
            ts = time.strftime("%m-%d %H:%M")
            out[name] = ("\n[%s] %s" % (ts, note))[: d.get("max_len") or 60]
    return out


def preview(db, task, spec, params, engine):
    """预演：只统计会影响多少行。

    COUNT(*) 在无索引时是全表扫，预演可能几十秒，而它在 /api/chat 的同步路径里。
    加 MAX_EXECUTION_TIME 让数据库侧自己断掉，并把"预演失败"和"预演为 0 行"
    区分开——以前预演失败会直接冒成 INTERNAL，用户连确认卡片都看不到。
    """
    sql = _render(spec["sql"], db)
    where = re.split(r"\bWHERE\b", sql, flags=re.I)[-1]
    tname = _table_of(sql)
    cnt = ("SELECT /*+ MAX_EXECUTION_TIME(%d) */ COUNT(*) FROM `%s`.`%s` WHERE %s"
           % (_preview_timeout_ms(), db, tname, where))
    out = {"task": task, "would_affect": None, "table": tname,
           "params": params, "sql": sql}
    try:
        with engine.connect() as c:
            out["would_affect"] = int(c.execute(text(cnt), params).scalar() or 0)
    except Exception as e:  # noqa: BLE001
        out["preview_error"] = "%s: %s" % (type(e).__name__, str(e)[:180])
    return out


def _preview_timeout_ms():
    try:
        return max(500, int(os.environ.get("DML_PREVIEW_TIMEOUT_MS") or 3000))
    except (TypeError, ValueError):
        return 3000


def _ensure_audit(engine, db, atable):
    with engine.begin() as c:
        c.execute(text(
            "CREATE TABLE IF NOT EXISTS `%s`.`%s` ("
            " id BIGINT AUTO_INCREMENT PRIMARY KEY,"
            " op VARCHAR(64) NOT NULL,"
            " tbl VARCHAR(128), params TEXT, affected INT, ok TINYINT,"
            " message VARCHAR(255), created_at DATETIME DEFAULT CURRENT_TIMESTAMP"
            ") ENGINE=InnoDB" % (db, atable)))


def _split_where(where):
    """把 WHERE 拆成 (业务条件, 乐观锁条件)。

    乐观锁条件指 `:expect_*` 绑定的那几段。用途：affected=0 时分别判断
    "行不存在" / "被并发改过" / "值本来就没变"。
    """
    base, exp = [], []
    for part in re.split(r"\bAND\b", where or "", flags=re.I):
        p = part.strip()
        if not p:
            continue
        (exp if re.search(r":expect_\w+", p) else base).append(p)
    return " AND ".join(base), " AND ".join(exp)


def _count(engine, db, tname, where, params):
    sql = "SELECT COUNT(*) FROM `%s`.`%s` WHERE %s" % (db, tname, where)
    with engine.connect() as c:
        return int(c.execute(text(sql), params).scalar() or 0)


def execute(db, task, spec, params, engine, dry_run=True, note="", actor=""):
    _check_sql(spec["sql"], spec)
    clean = _validate_params(spec, params)
    clean = _auto_params(spec, clean, note)
    sql = _render(spec["sql"], db)

    if dry_run:
        p = preview(db, task, spec, clean, engine)
        p["dry_run"] = True
        return p

    g = spec.get("guard") or {}
    expect = g.get("expect_affected") or [1]
    atable = (spec.get("audit") or {}).get("table", "_dml_audit")
    tname = _table_of(sql)
    where = re.split(r"\bWHERE\b", sql, flags=re.I)[-1]

    # 审计表建不出来不能阻断业务写：
    # 最小权限账号（只给 UPDATE）会让 CREATE TABLE 失败，以前这会让**所有写操作**
    # 在业务写入前就报 INTERNAL（审计 P1 #14）。
    # 降级为"平台层审计"——confirm 时平台一定会写 audit 表，痕迹不会丢。
    audit_degraded = False
    try:
        _ensure_audit(engine, db, atable)
    except Exception as e:  # noqa: BLE001
        audit_degraded = True
        sys.stderr.write("[dml] 审计表不可用（%s: %s），本次写操作继续，"
                         "审计改由平台层记录\n" % (type(e).__name__, str(e)[:160]))

    t0 = time.time()
    # 第一段：只做业务写入。
    # 教训（实测 3 次踩坑）：with engine.begin() 内部抛任何自定义异常，
    # SQLAlchemy 都会包成事务异常，外层 except DmlError 接不住 -> 变成 INTERNAL。
    # 所以块内绝不抛异常：正常执行，块外用 rowcount 判断该不该保留。
    n = 0
    with engine.begin() as c:
        res = c.execute(text(sql), clean)
        n = res.rowcount
        ok = n in expect
        if not ok:
            # 块内主动回滚：c.rollback() 后正常退出 with，不走异常路径
            c.rollback()

    # affected=0 有三种完全不同的原因，不能一律报"乐观锁拦截"：
    #   行不存在 / 被并发改过 / 值本来就没变（幂等重复确认）
    unchanged = False
    diag = None
    if not ok and n == 0:
        base_where, _exp = _split_where(where)
        try:
            exists = _count(engine, db, tname, base_where, clean) if base_where else None
            if exists == 0:
                diag = "not_found"
            elif exists:
                matched = _count(engine, db, tname, where, clean)
                if matched > 0:
                    # 匹配到了行，但 UPDATE 行数 0 => 各字段已经是目标值
                    diag = "unchanged"
                    ok = True
                    unchanged = True
                else:
                    diag = "locked"
        except Exception as e:  # noqa: BLE001  诊断失败不影响主判定
            diag = "unknown"
            sys.stderr.write("[dml] affected=0 诊断失败：%s\n" % e)

    # 第二段：审计单独提交（失败也要留下痕迹）
    msg = "ok" if ok else ("affected=%d != expect=%s，已回滚" % (n, expect))
    if unchanged:
        msg = "affected=0，目标值与原值相同（幂等，未改动）"
    if diag == "not_found":
        msg = "affected=0，按业务键找不到记录"
    if audit_degraded:
        msg += " [audit_degraded]"
    if actor:
        msg += " actor=%s" % actor
    try:
        with engine.begin() as c2:
            c2.execute(text(
                "INSERT INTO `%s`.`%s` (op, tbl, params, affected, ok, message) "
                "VALUES (:op, :tb, :ps, :af, :ok, :msg)" % (db, atable)),
                {"op": task, "tb": tname,
                 "ps": json.dumps(clean, ensure_ascii=False),
                 "af": n, "ok": 1 if ok else 0, "msg": msg})
    except Exception:  # noqa: BLE001  审计失败不能掩盖业务结果
        audit_degraded = True

    if not ok:
        if diag == "not_found":
            raise DmlError(
                "AFFECTED_MISMATCH",
                "按业务键找不到记录（affected=0），已回滚",
                "确认主键/单号是否正确；或用 nl2s 先查一下这条记录是否存在")
        raise DmlError(
            "AFFECTED_MISMATCH",
            "预期影响 %s 行，实际 %d 行，已回滚" % (expect, n),
            "记录可能不存在，或当前状态已被并发修改（乐观锁生效）")

    return {"task": task, "affected": n, "table": tname,
            "elapsed_ms": int((time.time() - t0) * 1000),
            "dry_run": False, "sql": sql, "params": clean,
            "unchanged": unchanged, "audit_degraded": audit_degraded,
            "diagnosis": diag or ""}