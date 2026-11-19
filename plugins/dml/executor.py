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
            if isinstance(v, bool) or not isinstance(v, int):
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    raise DmlError("BAD_PARAMS", "参数 %s 必须是整数" % name)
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


def _render(sql_tpl, db):
    body = sql_tpl.replace("{db}", "")
    if "{" in body or "}" in body:
        raise DmlError("TEMPLATE_UNSAFE", "模板只允许 {db} 占位符")
    if not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff]+", db or ""):
        raise DmlError("BAD_PARAMS", "非法库名: %r" % db)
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
    sql = _render(spec["sql"], db)
    where = re.split(r"\bWHERE\b", sql, flags=re.I)[-1]
    tname = _table_of(sql)
    cnt = "SELECT COUNT(*) FROM `%s`.`%s` WHERE %s" % (db, tname, where)
    with engine.connect() as c:
        n = c.execute(text(cnt), params).scalar()
    return {"task": task, "would_affect": int(n or 0), "table": tname,
            "params": params, "sql": sql}


def _ensure_audit(engine, db, atable):
    with engine.begin() as c:
        c.execute(text(
            "CREATE TABLE IF NOT EXISTS `%s`.`%s` ("
            " id BIGINT AUTO_INCREMENT PRIMARY KEY,"
            " op VARCHAR(64) NOT NULL,"
            " tbl VARCHAR(128), params TEXT, affected INT, ok TINYINT,"
            " message VARCHAR(255), created_at DATETIME DEFAULT CURRENT_TIMESTAMP"
            ") ENGINE=InnoDB" % (db, atable)))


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
    _ensure_audit(engine, db, atable)
    tname = _table_of(sql)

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

    # 第二段：审计单独提交（失败也要留下痕迹）
    mismatch = None if ok else n
    msg = "ok" if ok else ("affected=%d != expect=%s，已回滚" % (n, expect))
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
        pass

    if not ok:
        raise DmlError(
            "AFFECTED_MISMATCH",
            "预期影响 %s 行，实际 %d 行，已回滚" % (expect, n),
            "记录可能不存在，或当前状态已被并发修改（乐观锁生效）")

    if not ok:
        raise DmlError(
            "AFFECTED_MISMATCH",
            "预期影响 %s 行，实际 %d 行，已回滚" % (expect, n),
            "记录可能不存在，或当前状态已被并发修改（乐观锁生效）")

    return {"task": task, "affected": n, "table": tname,
            "elapsed_ms": int((time.time() - t0) * 1000),
            "dry_run": False, "sql": sql, "params": clean}