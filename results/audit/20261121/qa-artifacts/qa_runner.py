# -*- coding: utf-8 -*-
"""QA 黑盒验收执行器（只写 results/audit/20261121/qa-artifacts/ 下的证据）。

用法：
    python qa_runner.py phase_a     健康检查 / 登录 / 权限 / 前端静态页
    python qa_runner.py phase_b     真实 LLM 读问答（5 条 + 澄清 + 长文本 + 不存在会话）
    python qa_runner.py phase_c     写确认链路（needs_confirm / confirm / 幂等 / cancel）
    python qa_runner.py phase_d     边界用例（空/超长/坏 JSON/超大 body/不存在库或会话/导出/权限）
    python qa_runner.py phase_e     插件 CLI 契约
    python qa_runner.py phase_f     前端页面 200 + JS 语法检查
    python qa_runner.py phase_g     PLATFORM_DEMO_LOGIN=0 行为（需以该配置启动的服务）

前置：平台服务已在 127.0.0.1:8812 运行。
约束：不读/不输出 .env 密钥与口令明文；所有请求/响应证据落盘。
"""
import http.client as httpclient
import json
import os
import re
import socket
import subprocess
import sys
import time

ROOT = os.getcwd()
AGENT_ROOT = ROOT
OUT = os.path.join(ROOT, "results", "audit", "20261121", "qa-artifacts")
RESP_DIR = os.path.join(OUT, "responses")
TMP_DIR = os.path.join(OUT, "tmp")
STATE_PATH = os.path.join(OUT, "state.json")
HOST = "127.0.0.1"
PORT = int(os.environ.get("QA_PORT") or 8812)
PY = os.environ.get("QA_PY") or sys.executable

sys.path.insert(0, ROOT)

CASES = []


# ------------------------------------------------------------------ 工具
def _mkdirs():
    for d in (OUT, RESP_DIR, TMP_DIR):
        os.makedirs(d, exist_ok=True)


def trunc(v, n=700):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    s = s.replace("\n", "\\n")
    return s if len(s) <= n else s[:n] + "...(截断)"


def save_response(cid, r):
    try:
        payload = {
            "status": r["status"],
            "ms": r["ms"],
            "headers": {k: v for k, v in r["headers"].items()
                        if k.lower() in ("content-type", "set-cookie",
                                         "location", "content-disposition")},
            "body": r["json"] if r["json"] is not None else r["text"][:8000],
        }
        # 响应里不落 Set-Cookie 的具体值（会话令牌），只落是否存在
        sc = payload["headers"].get("Set-Cookie")
        if sc:
            payload["headers"]["Set-Cookie"] = "存在（值已脱敏）"
        with open(os.path.join(RESP_DIR, cid + ".json"), "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
    except Exception as e:  # noqa: BLE001
        print("save_response failed %s: %s" % (cid, e))


def rec(cid, typ, cmd, expect, ok, actual, ms, note=""):
    row = {"id": cid, "type": typ, "cmd": cmd, "expect": expect,
           "ok": bool(ok), "ms": ms, "actual": trunc(actual), "note": note}
    CASES.append(row)
    print(("PASS " if ok else "FAIL ") + cid + " %5dms | " % ms + trunc(actual, 150))
    return row


def save_phase(phase, extra=None):
    passed = sum(1 for c in CASES if c["ok"])
    path = os.path.join(OUT, "results_%s.json" % phase)
    merged = []
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                old = (json.load(f) or {}).get("cases") or []
            merged = [c for c in old if c.get("id") not in {x["id"] for x in CASES}]
        except Exception:  # noqa: BLE001
            merged = []
    merged += CASES
    passed_all = sum(1 for c in merged if c["ok"])
    payload = {"phase": phase, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "total": len(merged), "passed": passed_all,
               "failed": len(merged) - passed_all, "cases": merged}
    if extra:
        payload["extra"] = extra
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
    print("\n[%s] 本批 %d 条（通过 %d，失败 %d）；累计 %d 条 -> %s"
          % (phase, len(CASES), passed, len(CASES) - passed, len(merged), path))
    return payload


def http(method, path, body=None, raw_body=None, cookie=None, origin=None,
         timeout=220, extra_headers=None):
    conn = httpclient.HTTPConnection(HOST, PORT, timeout=timeout)
    headers = dict(extra_headers or {})
    data = None
    if raw_body is not None:
        data = raw_body
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
    if cookie:
        headers["Cookie"] = cookie
    if origin:
        headers["Origin"] = origin
    t0 = time.time()
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        rheaders = dict(resp.getheaders())
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    ms = int((time.time() - t0) * 1000)
    text = raw.decode("utf-8", "replace")
    try:
        js = json.loads(text)
    except Exception:  # noqa: BLE001
        js = None
    return {"status": status, "headers": rheaders, "text": text,
            "json": js, "ms": ms}


def cookie_of(r):
    sc = r["headers"].get("Set-Cookie") or ""
    first = sc.split(";")[0].strip()
    return first if "=" in first else ""


def demo_login(role):
    r = http("POST", "/api/login/demo", body={"role": role})
    return r, cookie_of(r)


def password_login(uid):
    """用配置里的口令登录（口令只在内存中使用，绝不打印/落盘）。"""
    from platform_app import auth as authmod
    pwd = authmod.default_password()
    if not pwd:
        return None, ""
    r = http("POST", "/api/login", body={"user_id": uid, "password": pwd})
    return r, cookie_of(r)


def new_session(cookie, title):
    r = http("POST", "/api/sessions", body={"title": title}, cookie=cookie)
    js = r["json"] or {}
    return js.get("session_id"), r


def ask(cookie, text, db=None, sid=None, extra=None, cid="chat", save=True):
    body = {"text": text}
    if db:
        body["db"] = db
    if sid:
        body["session_id"] = sid
    if extra:
        body.update(extra)
    r = http("POST", "/api/chat", body=body, cookie=cookie, timeout=240)
    if save:
        save_response(cid, r)
    return r


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def update_state(**kw):
    st = load_state()
    st.update(kw)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    return st


def db_select(sql, db="excel_import", max_rows=20):
    """只读核对（用产品自己的只读账号链路）。"""
    from plugins.nl2s import db as d
    rows, cols, err = d.execute(sql, db, max_rows)
    return rows, cols, err


def remark_now():
    rows, cols, err = db_select("SELECT remark FROM 04_fact_order WHERE order_id=3001")
    if err or not rows:
        return None, err
    return (rows[0].get("remark") or ""), None


# ================================================================== A
def phase_a():
    _mkdirs()
    # A01-A02 无需登录的探活接口
    r = http("GET", "/api/health")
    js = r["json"] or {}
    rec("A01", "API", "GET /api/health（未登录）",
        "200；ok=true；插件 dml/e2s/kb/nl2s；write_plugins 含 dml",
        r["status"] == 200 and js.get("ok") is True
        and {"nl2s", "dml", "e2s", "kb"}.issubset(set(js.get("plugins") or []))
        and "dml" in (js.get("write_plugins") or []),
        "status=%s plugins=%s write=%s llm=%s"
        % (r["status"], js.get("plugins"), js.get("write_plugins"),
           (js.get("llm") or {}).get("open")), r["ms"])
    save_response("A01", r)

    r = http("GET", "/api/users")
    js = r["json"] or {}
    users = js.get("users") or []
    minimal = all(set(u.keys()) <= {"id", "name"} for u in users)
    rec("A02", "API", "GET /api/users（未登录）",
        "200；仅返回 id/name（不泄露角色/部门）",
        r["status"] == 200 and len(users) >= 4 and minimal,
        "status=%s users=%s" % (r["status"], users), r["ms"])
    save_response("A02", r)

    # A03-A05 快捷登录
    r, boss_cookie = demo_login("boss")
    js = r["json"] or {}
    sc = r["headers"].get("Set-Cookie") or ""
    rec("A03", "API", "POST /api/login/demo {role:boss}",
        "200；ok=true；user=u_boss；Set-Cookie HttpOnly + SameSite=Strict",
        r["status"] == 200 and js.get("ok") is True
        and (js.get("user") or {}).get("id") == "u_boss"
        and "HttpOnly" in sc and "SameSite=Strict" in sc,
        "status=%s ok=%s user=%s cookie_flags=%s"
        % (r["status"], js.get("ok"), (js.get("user") or {}).get("id"),
           [x for x in ("HttpOnly", "SameSite=Strict", "Path=/") if x in sc]),
        r["ms"])
    save_response("A03", r)

    users = {"analyst": "u_analyst", "cs": "u_cs", "ops": "u_ops"}
    cookies = {"boss": boss_cookie}
    role_ok = True
    detail = []
    for role, uid in users.items():
        rr, ck = demo_login(role)
        jj = rr["json"] or {}
        cookies[role] = ck
        got = (jj.get("user") or {}).get("id")
        role_ok = role_ok and rr["status"] == 200 and got == uid and bool(ck)
        detail.append("%s->%s" % (role, got))
    rec("A04", "API", "POST /api/login/demo 四个角色",
        "每个角色 200 且映射到对应账号，Cookie 可用",
        role_ok, "status/role: " + ",".join(detail), 0)

    r = http("POST", "/api/login/demo", body={"role": "nope"})
    rec("A05", "API", "POST /api/login/demo {role:nope}",
        "400；未知角色", r["status"] == 400 and (r["json"] or {}).get("ok") is False,
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    r = http("POST", "/api/login/demo", body={})
    rec("A06", "API", "POST /api/login/demo {}（缺 role）",
        "400；未知角色或账号", r["status"] == 400,
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    # A07-A11 未登录访问 / 无 Cookie
    anon = [
        ("A07", "GET", "/api/sessions"),
        ("A08", "POST", "/api/chat"),
        ("A09", "GET", "/api/audit"),
        ("A10", "DELETE", "/api/sessions/s_x"),
    ]
    for cid, m, p in anon:
        body = {"text": "hi"} if m == "POST" else None
        rr = http(m, p, body=body)
        jj = rr["json"] or {}
        rec(cid, "API", "%s %s（无 Cookie）" % (m, p),
            "401；login_required=true", rr["status"] == 401
            and jj.get("login_required") is True,
            "status=%s body=%s" % (rr["status"], trunc(jj)), rr["ms"])

    r = http("GET", "/")
    rec("A12", "API", "GET /（未登录）",
        "200 返回登录页 HTML（不重定向）",
        r["status"] == 200 and "<html" in r["text"].lower(),
        "status=%s bytes=%d" % (r["status"], len(r["text"].encode("utf-8"))), r["ms"])

    # A13 口令登录：正确口令（口令不打印）
    r, pwd_cookie = password_login("u_boss")
    ok = bool(r) and r["status"] == 200 and (r["json"] or {}).get("ok") is True \
        and bool(pwd_cookie)
    rec("A13", "API", "POST /api/login {u_boss, 配置口令}",
        "200；ok=true；下发会话 Cookie（口令不记录）",
        ok, "status=%s ok=%s cookie=有/无"
        % (r["status"] if r else "-", (r["json"] or {}).get("ok") if r else None),
        r["ms"] if r else 0,
        note="口令来自 .env（PLATFORM_DEFAULT_PASSWORD），本报告不输出明文")
    if r:
        save_response("A13", r)

    # A14 错误口令（只试 1 次，避免触发账号/IP 锁定）
    r = http("POST", "/api/login",
             body={"user_id": "u_cs", "password": "qa-wrong-password-xyz"})
    rec("A14", "API", "POST /api/login {u_cs, 错误口令}",
        "401；账号或口令错误（错误口令不进入响应）",
        r["status"] == 401 and "qa-wrong-password-xyz" not in r["text"],
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    # A15 登出后旧 Cookie 失效
    r = http("POST", "/api/logout", body={}, cookie=boss_cookie)
    after = http("GET", "/api/sessions", cookie=boss_cookie)
    rec("A15", "API", "POST /api/logout 后用旧 Cookie 访问 /api/sessions",
        "登出 200；旧 Cookie 访问 401",
        r["status"] == 200 and (r["json"] or {}).get("ok") is True
        and after["status"] == 401,
        "logout=%s after=%s" % (r["status"], after["status"]), r["ms"] + after["ms"])

    # A16 /api/role + /api/dbs（重新快捷登录，更新 boss Cookie）
    rr, boss_cookie = demo_login("boss")
    cookies["boss"] = boss_cookie
    r = http("GET", "/api/role", cookie=boss_cookie)
    js = r["json"] or {}
    perm = js.get("perm") or {}
    rec("A16", "API", "GET /api/role（boss）",
        "200；role=boss；plugins 含 4 个插件；pages 含 audit",
        r["status"] == 200 and (js.get("user") or {}).get("role") == "boss"
        and len(perm.get("plugins") or []) == 4 and "audit" in (perm.get("pages") or []),
        "status=%s role=%s plugins=%s pages=%s"
        % (r["status"], js.get("user", {}).get("role"), perm.get("plugins"),
           perm.get("pages")), r["ms"])

    r = http("GET", "/api/dbs", cookie=boss_cookie)
    js = r["json"] or {}
    items = js.get("items") or []
    rec("A17", "API", "GET /api/dbs（boss）",
        "200；ok=true；库清单含 excel_import/demo_aftersale 且标注 configured",
        r["status"] == 200 and js.get("ok") is True
        and {"excel_import", "demo_aftersale"}.issubset(set(js.get("dbs") or []))
        and any(i.get("name") == "excel_import" and i.get("configured") for i in items),
        "status=%s dbs=%s" % (r["status"], js.get("dbs")), r["ms"])
    save_response("A17", r)

    # A18-A20 /api/audit 页面级权限
    perm_results = {}
    for role in ("boss", "analyst", "cs", "ops"):
        rr = http("GET", "/api/audit", cookie=cookies.get(role) or "")
        perm_results[role] = (rr["status"], rr["json"] is not None
                              and (rr["json"] or {}).get("ok") is not False)
    expect = {"boss": 200, "analyst": 403, "cs": 403, "ops": 200}
    rec("A18", "API", "GET /api/audit 四个角色（页面权限）",
        "boss/ops=200；analyst/cs=403（ROLE_PAGES 硬拦）",
        all(perm_results[k][0] == v for k, v in expect.items()),
        json.dumps(perm_results, ensure_ascii=False), 0)

    # A19 /api/stats/summary：analyst 有 dashboard，cs 没有
    r1 = http("GET", "/api/stats/summary?days=7", cookie=cookies["analyst"])
    r2 = http("GET", "/api/stats/summary?days=7", cookie=cookies["cs"])
    rec("A20", "API", "GET /api/stats/summary（analyst vs cs）",
        "analyst=200（有 dashboard 页）；cs=403",
        r1["status"] == 200 and r2["status"] == 403,
        "analyst=%s cs=%s" % (r1["status"], r2["status"]), r1["ms"] + r2["ms"])

    # A21 CSRF：带外站 Origin 的 POST 应 403
    r = http("POST", "/api/sessions", body={"title": "csrf"},
             cookie=cookies["boss"], origin="http://evil.example.com")
    rec("A21", "API", "POST /api/sessions + Origin: http://evil.example.com",
        "403；跨站请求被拒绝",
        r["status"] == 403 and "跨站" in r["text"],
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    # A22 请求体 user_id 冒充 boss：身份来自服务端会话
    r = http("GET", "/api/audit", cookie=cookies["cs"])
    r2 = http("POST", "/api/sessions", body={"title": "spoof", "user_id": "u_boss"},
              cookie=cookies["cs"])
    sid = (r2["json"] or {}).get("session_id")
    rec("A22", "API", "cs 会话 + 请求体 user_id=u_boss",
        "仍按 cs 鉴权：/api/audit=403；新建会话归属 cs",
        r["status"] == 403 and r2["status"] == 200,
        "audit=%s session_created=%s" % (r["status"], bool(sid)), r["ms"] + r2["ms"],
        note="session_id=%s" % sid)
    if sid:
        update_state(spoof_sid=sid)

    # A23 不存在路由
    r = http("GET", "/api/definitely-not-exist", cookie=cookies["boss"])
    rec("A23", "API", "GET /api/definitely-not-exist",
        "404；not found", r["status"] == 404,
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    # A25-A28 自助改口令 /api/password
    r = http("POST", "/api/password",
             body={"new_password": "123", "confirm": "123"},
             cookie=cookies["analyst"])
    rec("A25", "API", "POST /api/password 口令过短（3 位）",
        "400；口令至少 6 位", r["status"] == 400
        and "至少" in (r["text"] or ""),
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    r = http("POST", "/api/password",
             body={"new_password": "qa-temp-123456",
                   "confirm": "qa-temp-123457"},
             cookie=cookies["analyst"])
    rec("A26", "API", "POST /api/password 两次输入不一致",
        "400；两次口令不一致", r["status"] == 400,
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    r = http("POST", "/api/password",
             body={"new_password": "qa-temp-123456",
                   "confirm": "qa-temp-123456"},
             cookie=cookies["analyst"])
    rec("A27", "API", "POST /api/password 合法新口令",
        "200；改密成功；响应不回显口令", r["status"] == 200
        and (r["json"] or {}).get("ok") is True
        and "qa-temp-123456" not in (r["text"] or ""),
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    r = http("POST", "/api/login",
             body={"user_id": "u_analyst", "password": "qa-temp-123456"})
    rec("A28", "API", "用新口令重新登录 u_analyst",
        "200；ok=true（改口令即时生效）", r["status"] == 200
        and (r["json"] or {}).get("ok") is True,
        "status=%s ok=%s" % (r["status"], (r["json"] or {}).get("ok")),
        r["ms"], note="测试后在恢复平台库时一并还原，不影响交付数据")

    # A24 Content-Length 非法（原始 socket）
    try:
        s = socket.create_connection((HOST, PORT), timeout=15)
        s.sendall(b"POST /api/chat HTTP/1.1\r\nHost: %s:%d\r\n"
                  b"Content-Type: application/json\r\nContent-Length: abc\r\n"
                  b"Connection: close\r\n\r\n" % (HOST.encode(), PORT))
        data = b""
        while True:
            ch = s.recv(4096)
            if not ch:
                break
            data += ch
        s.close()
        head = data.split(b"\r\n\r\n", 1)
        status_line = head[0].split(b"\r\n")[0].decode("latin1")
        body = head[1].decode("utf-8", "replace") if len(head) > 1 else ""
        rec("A24", "API", "原始 socket：Content-Length: abc",
            "400；请求体不合法",
            " 400 " in status_line and "不合法" in body,
            "%s | %s" % (status_line, trunc(body, 200)), 0)
    except Exception as e:  # noqa: BLE001
        rec("A24", "API", "原始 socket：Content-Length: abc", "400",
            False, "异常 %s: %s" % (type(e).__name__, e), 0)

    update_state(cookies_ok=True)
    save_phase("A")


# ================================================================== B
def _first_int(answer):
    m = re.search(r"\*\*([\d.]+)\*\*", answer or "")
    return m.group(1) if m else None


def _sessions_count(cookie, sid):
    r = http("GET", "/api/sessions/%s" % sid, cookie=cookie)
    return len((r["json"] or {}).get("messages") or []), r


def _metric_value(answer):
    """从回答里取指标数值：优先表格数据单元格，其次 **N**。"""
    lines = [l for l in (answer or "").splitlines() if l.strip().startswith("|")]
    if len(lines) >= 3:
        cells = [c.strip() for c in lines[2].strip("|").split("|")]
        for c in cells:
            if re.fullmatch(r"-?[\d.]+", c):
                return c
    m = re.search(r"\*\*([\d.]+)\*\*", answer or "")
    return m.group(1) if m else None


def _b1(boss):
    sid, _ = new_session(boss, "QA-B1-城市订单数")
    r = ask(boss, "每个城市的订单数", db="excel_import", sid=sid, cid="B1")
    js = r["json"] or {}
    ans = js.get("answer") or ""
    ok = (r["status"] == 200 and js.get("ok") is True
          and js.get("llm_hops") == 0 and js.get("path") == "metric"
          and "共 **16** 行" in ans and "深圳" in ans and "口径" in ans
          and ans.count("| 1 |") == 16)
    rec("B1", "E2E", 'POST /api/chat {"text":"每个城市的订单数","db":"excel_import"}',
        "指标快路径：0 LLM；口径=已付状态订单，16 个城市各 1 单 + 口径说明",
        ok, "status=%s ok=%s path=%s hop=%s answer=%s"
        % (r["status"], js.get("ok"), js.get("path"), js.get("llm_hops"),
           trunc(ans, 300)), r["ms"], note="session=%s" % sid)
    update_state(b1_sid=sid, b1={"ok": js.get("ok"), "path": js.get("path"),
                                 "llm_hops": js.get("llm_hops"), "ms": r["ms"]})


def _b2(boss):
    sid, _ = new_session(boss, "QA-B2-销售Top5商品")
    r = ask(boss, "销售额最高的前5个商品", db="excel_import", sid=sid, cid="B2")
    js = r["json"] or {}
    ans = js.get("answer") or ""
    golden = ["6299", "5699", "5399", "3999", "3398"]
    hit = [g for g in golden if g in ans]
    ok = r["status"] == 200 and js.get("ok") is True and len(hit) >= 3
    rec("B2", "E2E", 'POST /api/chat {"text":"销售额最高的前5个商品"}',
        "200；ok=true；答案含黄金值（6299/5699/5399/3999/3398 至少 3 个）",
        ok, "status=%s ok=%s plugin=%s hops=%s 命中=%s answer=%s"
        % (r["status"], js.get("ok"), js.get("plugin"), js.get("llm_hops"),
           hit, trunc(ans, 320)), r["ms"], note="session=%s" % sid)
    update_state(b2={"ok": js.get("ok"), "plugin": js.get("plugin"),
                     "llm_hops": js.get("llm_hops"), "golden_hit": hit,
                     "ms": r["ms"]})


def _b3(boss):
    sid, _ = new_session(boss, "QA-B3-订单状态")
    r = ask(boss, "订单 SO202601050001 什么状态", sid=sid, cid="B3")
    js = r["json"] or {}
    ans = js.get("answer") or ""
    ok = r["status"] == 200 and js.get("ok") is True and \
        ("completed" in ans.lower() or "已完成" in ans)
    rec("B3", "E2E", 'POST /api/chat {"text":"订单 SO202601050001 什么状态"}',
        "200；ok=true；答出 completed / 已完成",
        ok, "status=%s ok=%s plugin=%s hops=%s answer=%s"
        % (r["status"], js.get("ok"), js.get("plugin"), js.get("llm_hops"),
           trunc(ans, 320)), r["ms"], note="session=%s" % sid)
    update_state(b3={"ok": js.get("ok"), "plugin": js.get("plugin"),
                     "llm_hops": js.get("llm_hops"), "ms": r["ms"]})


def _b4(boss):
    sid, _ = new_session(boss, "QA-B4-售后工单量")
    r = ask(boss, "demo_aftersale 工单量", sid=sid, cid="B4")
    js = r["json"] or {}
    ans = js.get("answer") or ""
    val = _metric_value(ans)
    fast = js.get("llm_hops") == 0 and js.get("path") == "metric"
    ok = r["status"] == 200 and js.get("ok") is True and val == "12"
    rec("B4", "E2E", 'POST /api/chat {"text":"demo_aftersale 工单量"}',
        "200；答出 12（售后库工单量）；理想为 0 LLM 指标快路径",
        ok, "status=%s ok=%s value=%s path=%s hop=%s 快路径=%s answer=%s"
        % (r["status"], js.get("ok"), val, js.get("path"), js.get("llm_hops"),
           fast, trunc(ans, 260)), r["ms"], note="session=%s" % sid)
    update_state(b4={"ok": js.get("ok"), "value": val, "fast_path": fast,
                     "path": js.get("path"), "llm_hops": js.get("llm_hops"),
                     "ms": r["ms"]},
                 b4_degraded=(val == "12" and not fast))


def _b5(boss):
    # B5a 跨库歧义「工单量」-> 澄清
    sid, _ = new_session(boss, "QA-B5-跨库歧义")
    r = ask(boss, "工单量", sid=sid, cid="B5-clarify")
    js = r["json"] or {}
    opts = js.get("options") or []
    ok1 = (r["status"] == 200 and js.get("needs_clarify") is True
           and len(opts) == 2 and (opts[0].get("db") == "demo_aftersale")
           and js.get("llm_hops") == 0)
    rec("B5a", "E2E", 'POST /api/chat {"text":"工单量"}（跨库歧义词）',
        "0 LLM；needs_clarify=true；2 个候选且第 1 个为 demo_aftersale 工单量",
        ok1, "status=%s clarify=%s opts=%s hop=%s answer=%s"
        % (r["status"], js.get("needs_clarify"), opts, js.get("llm_hops"),
           trunc(js.get("answer"), 260)), r["ms"], note="session=%s" % sid)

    r2 = ask(boss, "1", sid=sid, cid="B5-answer1")
    j2 = r2["json"] or {}
    ans2 = j2.get("answer") or ""
    val2 = _first_int(ans2)
    ok2 = r2["status"] == 200 and j2.get("ok") is True and val2 == "12" \
        and j2.get("llm_hops") == 0
    rec("B5b", "E2E", '同会话回复 "1"（按所选选项执行）',
        "0 LLM；ticket_count=12（demo_aftersale 工单量）",
        ok2, "status=%s ok=%s value=%s path=%s hop=%s answer=%s"
        % (r2["status"], j2.get("ok"), val2, j2.get("path"),
           j2.get("llm_hops"), trunc(ans2, 240)), r2["ms"],
        note="session=%s" % sid)

    # B5c 库选择器选了 demo_aftersale 仍弹歧义（选择器未参与指标快路径）
    sid2, _ = new_session(boss, "QA-B5c-选择器消歧")
    r3 = ask(boss, "工单量", db="demo_aftersale", sid=sid2, cid="B5c-db-selector")
    j3 = r3["json"] or {}
    opts3 = j3.get("options") or []
    rec("B5c", "E2E", 'POST /api/chat {"text":"工单量","db":"demo_aftersale"}',
        "已显式选择 demo_aftersale 时不应再弹跨库歧义，应直接按该库指标回答",
        not (j3.get("needs_clarify") is True and len(opts3) == 2),
        "status=%s clarify=%s opts=%s hop=%s"
        % (r3["status"], j3.get("needs_clarify"),
           [(o.get("db"), o.get("metric")) for o in opts3], j3.get("llm_hops")),
        r3["ms"], note="session=%s" % sid2)
    update_state(b5={"clarify_ok": ok1, "answer_ok": ok2, "value": val2})


def _b6(boss):
    sid, _ = new_session(boss, "QA-B6-超长输入")
    long_text = ("这是一段用于验收的超长输入说明材料。" * 900) + "请只回复：已收到。"
    r = ask(boss, long_text, sid=sid, cid="B6-long")
    js = r["json"] or {}
    rec("B6", "E2E", "POST /api/chat text=%d 字符（>1 万）" % len(long_text),
        "不崩溃、不 500；有明确答复；有耗时记录",
        r["status"] != 500 and isinstance(js, dict)
        and bool(js.get("answer") or js.get("error")),
        "status=%s ok=%s hop=%s answer=%s ms=%s"
        % (r["status"], js.get("ok"), js.get("llm_hops"),
           trunc(js.get("answer") or js.get("error"), 200), r["ms"]), r["ms"],
        note="input_chars=%d" % len(long_text))
    update_state(b6={"status": r["status"], "ms": r["ms"], "chars": len(long_text)})


def _b7(boss):
    bogus = "s_qa_nonexistent_20261121"
    n_before, _ = _sessions_count(boss, bogus)
    r = ask(boss, "你好", sid=bogus, cid="B7-bogus-session")
    js = r["json"] or {}
    n_after, rr = _sessions_count(boss, bogus)
    rec("B7", "E2E", 'POST /api/chat {"session_id":"%s","text":"你好"}' % bogus,
        "不存在的会话应被拒绝（4xx）；不应静默接受并产生孤儿消息",
        r["status"] in (400, 404),
        "status=%s ok=%s 返回 session_id=%s 消息数 %d->%d"
        % (r["status"], js.get("ok"), js.get("session_id"), n_before, n_after),
        r["ms"], note="实测：接受并写入孤儿消息（缺陷候选）"
        if n_after else "实测：未写入")
    update_state(b7={"status": r["status"], "orphan_messages": n_after})


_B_FUNCS = {"B1": _b1, "B2": _b2, "B3": _b3, "B4": _b4,
            "B5": _b5, "B6": _b6, "B7": _b7}


def phase_b():
    _mkdirs()
    r, boss = demo_login("boss")
    if not boss:
        print("登录失败，终止")
        return
    keys = (sys.argv[2].split(",") if len(sys.argv) > 2
            else list(_B_FUNCS.keys()))
    for k in keys:
        fn = _B_FUNCS.get(k)
        if fn:
            fn(boss)
    with open(os.path.join(OUT, "read_answers.json"), "w", encoding="utf-8") as f:
        json.dump(load_state(), f, ensure_ascii=False, indent=1, default=str)
    save_phase("B", extra={"run_keys": keys})


# ================================================================== C
# ================================================================== C
def phase_c():
    _mkdirs()
    remark_before, err = remark_now()
    if err:
        print("读取订单备注失败：%s" % err)
    r, boss = demo_login("boss")
    _, analyst = demo_login("analyst")
    _, ops = demo_login("ops")
    reuse = len(sys.argv) > 3
    if reuse:
        pid = sys.argv[2]
        sid = sys.argv[3]
        marker1 = sys.argv[4] if len(sys.argv) > 4 else "QA验收-周末送货"
        rp = http("GET", "/api/pending?session_id=%s" % sid, cookie=boss)
        plist = (rp["json"] or {}).get("pending") or []
        hit = [p for p in plist if p.get("id") == pid]
        pending = hit[0] if hit else {}
        r = {"status": rp["status"], "ms": 0,
             "json": {"needs_confirm": bool(hit)}}
        js = r["json"]
        print("[C1] 复用已存在的待确认项 pid=%s（不重复调 LLM 写链路）" % pid)
    else:
        sid, _ = new_session(boss, "QA-C-写确认链路")
        marker1 = "QA验收-周末送货"
        # C1 发起写意图 -> needs_confirm
        r = ask(boss, "给订单 3001 加个备注：%s" % marker1, sid=sid, cid="C1-write")
        js = r["json"] or {}
        pending = js.get("pending") or {}
    params = (pending.get("params") or {})
    inner = params.get("params") or {}
    task = params.get("task") or inner.get("task") or ""
    pid = pending.get("id")
    preview = pending.get("preview") or {}
    ok1 = (bool(pid) and pending.get("plugin") == "dml"
           and task == "order_remark_append"
           and str(inner.get("order_id")) == "3001"
           and preview.get("would_affect") == 1)
    rec("C1", "E2E",
        ("复用已有确认卡片 pid=%s（未新增 LLM 写链路）" % pid) if reuse else
        'POST /api/chat {"text":"给订单 3001 加个备注：%s"}' % marker1,
        "needs_confirm=true；pending.plugin=dml；task=order_remark_append；"
        "order_id=3001；preview.would_affect=1",
        ok1, "status=%s needs_confirm=%s plugin=%s task=%s order_id=%s preview=%s pid=%s"
        % (r["status"], js.get("needs_confirm"), pending.get("plugin"),
           task, inner.get("order_id"),
           trunc(preview, 220), pid), r["ms"],
        note="session=%s%s" % (sid, "（复用，不重复调 LLM）" if reuse else ""))
    if not ok1:
        print("写意图未按预期进入确认闸门，后续 confirm 用例跳过")
        save_phase("C", extra={"skipped": True})
        return
    update_state(c_sid=sid, c_pid=pid, c_marker=marker1,
                 remark_before=remark_before)

    # C2 analyst / ops 越权确认（不消耗 pending）
    ra = http("POST", "/api/confirm/%s" % pid, body={}, cookie=analyst)
    ja = ra["json"] or {}
    rec("C2a", "API", "analyst POST /api/confirm/<pid>",
        "ok=false；denied；角色无写权限", ja.get("ok") is False and ja.get("denied") is True,
        "status=%s body=%s" % (ra["status"], trunc(ja, 260)), ra["ms"])
    ro = http("POST", "/api/confirm/%s" % pid, body={}, cookie=ops)
    jo = ro["json"] or {}
    rec("C2b", "API", "ops POST /api/confirm/<boss 的 pid>",
        "ok=false；不属于该用户（owner 校验）",
        jo.get("ok") is False and jo.get("denied") is True,
        "status=%s body=%s" % (ro["status"], trunc(jo, 260)), ro["ms"])
    # 越权尝试后 boss 的 pending 应仍在
    rp = http("GET", "/api/pending?session_id=%s" % sid, cookie=boss)
    pend = (rp["json"] or {}).get("pending") or []
    rec("C2c", "API", "越权确认后 GET /api/pending（boss）",
        "待确认项仍在（越权不消耗 queue）",
        any(p.get("id") == pid for p in pend),
        "pending_ids=%s" % [p.get("id") for p in pend], rp["ms"])

    # C3 确认执行
    rc = http("POST", "/api/confirm/%s" % pid, body={}, cookie=boss)
    jc = rc["json"] or {}
    env = jc.get("envelope") or {}
    affected = (env.get("data") or {}).get("affected")
    rec("C3", "E2E", "boss POST /api/confirm/<pid>",
        "ok=true；affected=1；返回执行摘要",
        rc["status"] == 200 and jc.get("ok") is True and affected == 1,
        "status=%s ok=%s affected=%s answer=%s"
        % (rc["status"], jc.get("ok"), affected, trunc(jc.get("answer"), 200)),
        rc["ms"])
    save_response("C3-confirm", rc)

    # C4 重复 confirm：幂等，不能再写一次
    rc2 = http("POST", "/api/confirm/%s" % pid, body={}, cookie=boss)
    jc2 = rc2["json"] or {}
    rec("C4", "API", "重复 POST /api/confirm/<同一 pid>",
        "ok=false；提示已执行成功过；不产生第二次写入",
        jc2.get("ok") is False and ("已经执行成功" in (jc2.get("error") or "")
                                    or "SUCCEEDED" in json.dumps(jc2, ensure_ascii=False)),
        "status=%s body=%s" % (rc2["status"], trunc(jc2, 260)), rc2["ms"])

    # C5 pending 清空
    rp = http("GET", "/api/pending?session_id=%s" % sid, cookie=boss)
    pend = (rp["json"] or {}).get("pending") or []
    rec("C5", "API", "确认后 GET /api/pending",
        "该会话无 PENDING", len(pend) == 0,
        "pending=%d" % len(pend), rp["ms"])

    # C6 DB 侧核对：备注只追加了一次
    remark_after, err = remark_now()
    cnt = (remark_after or "").count(marker1)
    rec("C6", "DB", "只读核对 04_fact_order.order_id=3001 的 remark",
        "备注末尾追加了 %s 且只出现 1 次；原备注内容保留" % marker1,
        err is None and cnt == 1
        and (remark_before or "") in (remark_after or ""),
        "err=%s 出现次数=%d remark=%s" % (err, cnt, trunc(remark_after, 120)),
        0)

    # C7-C8 第二条写链路 -> 取消
    marker2 = "QA取消-不应落库"
    r = ask(boss, "给订单 3001 加个备注：%s" % marker2, sid=sid, cid="C7-write-cancel")
    js = r["json"] or {}
    pending2 = js.get("pending") or {}
    pid2 = pending2.get("id")
    rec("C7", "E2E", 'POST /api/chat {"text":"给订单 3001 加个备注：%s"}' % marker2,
        "needs_confirm=true；pending 存在",
        js.get("needs_confirm") is True and bool(pid2),
        "status=%s needs_confirm=%s pid=%s"
        % (r["status"], js.get("needs_confirm"), pid2), r["ms"])

    rcan = http("POST", "/api/cancel/%s" % pid2, body={}, cookie=boss)
    jcan = rcan["json"] or {}
    rec("C8a", "API", "POST /api/cancel/<pid2>",
        "ok=true；取消成功", jcan.get("ok") is True,
        "status=%s body=%s" % (rcan["status"], trunc(jcan, 200)), rcan["ms"])
    remark_c, _ = remark_now()
    cnt2 = (remark_c or "").count(marker2)
    rec("C8b", "DB", "取消后核对 remark",
        "取消的备注未落库（出现 0 次）", cnt2 == 0,
        "出现次数=%d remark=%s" % (cnt2, trunc(remark_c, 120)), 0)
    rpend = http("GET", "/api/pending?session_id=%s" % sid, cookie=boss)
    rec("C8c", "API", "取消后 GET /api/pending",
        "无 PENDING", len((rpend["json"] or {}).get("pending") or []) == 0,
        "pending=%d" % len((rpend["json"] or {}).get("pending") or []), rpend["ms"])

    # C9 重复取消 / 确认已取消项 / 不存在 pid
    rcan2 = http("POST", "/api/cancel/%s" % pid2, body={}, cookie=boss)
    rec("C9a", "API", "重复 POST /api/cancel/<pid2>",
        "ok=false；提示已被取消/不存在",
        (rcan2["json"] or {}).get("ok") is False,
        "body=%s" % trunc(rcan2["json"], 220), rcan2["ms"])
    rconf2 = http("POST", "/api/confirm/%s" % pid2, body={}, cookie=boss)
    rec("C9b", "API", "确认已取消的 pid",
        "ok=false；不允许执行已取消操作",
        (rconf2["json"] or {}).get("ok") is False,
        "body=%s" % trunc(rconf2["json"], 220), rconf2["ms"])
    rn = http("POST", "/api/confirm/p_nonexistent_qa", body={}, cookie=boss)
    rn2 = http("POST", "/api/cancel/p_nonexistent_qa", body={}, cookie=boss)
    rec("C9c", "API", "confirm/cancel 不存在 pid",
        "ok=false；不存在或已过期（HTTP 状态 200，错误在 body）",
        (rn["json"] or {}).get("ok") is False and (rn2["json"] or {}).get("ok") is False,
        "confirm=%s(%s) cancel=%s(%s)"
        % (rn["status"], (rn["json"] or {}).get("error"),
           rn2["status"], (rn2["json"] or {}).get("error")), rn["ms"] + rn2["ms"])

    # C10 审计留痕：require_confirm / write_confirmed / write_cancelled
    raudit = http("GET", "/api/audit", cookie=boss)
    audit = (raudit["json"] or {}).get("audit") or []
    text_audit = json.dumps(audit, ensure_ascii=False)
    wc = text_audit.count("write_confirmed")
    wcancel = text_audit.count("write_cancelled")
    rec("C10", "API", "GET /api/audit（boss）",
        "含 require_confirm / write_confirmed / write_cancelled 留痕",
        "require_confirm" in text_audit and wc >= 1 and wcancel >= 1,
        "write_confirmed=%d write_cancelled=%d require_confirm=%s audit_rows=%d"
        % (wc, wcancel, "require_confirm" in text_audit, len(audit)), raudit["ms"])
    save_response("C10-audit", raudit)

    result = {"write_confirmed": wc, "write_cancelled": wcancel,
              "remark_after": remark_after, "marker1_count": cnt,
              "marker2_count": cnt2}
    update_state(c_result=result)
    save_phase("C", extra=result)


# ================================================================== D
def phase_d():
    _mkdirs()
    st = load_state()
    r, boss = demo_login("boss")
    _, analyst = demo_login("analyst")
    _, cs = demo_login("cs")

    # D1-D2 空问题
    for cid, txt in (("D1", ""), ("D2", "   \t ")):
        r = http("POST", "/api/chat", body={"text": txt}, cookie=boss)
        rec(cid, "API", 'POST /api/chat {"text":"%s"}' % txt.replace("\t", "\\t"),
            "400；消息为空", r["status"] == 400 and "消息为空" in r["text"],
            "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    # D3 非法 JSON body
    r = http("POST", "/api/chat", raw_body=b"{not json", cookie=boss)
    rec("D3", "API", "POST /api/chat body=`{not json`",
        "400；请求体不合法", r["status"] == 400 and "不合法" in r["text"],
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    # D4 超大 body（3MB > 2MB 上限）-> 413（原始 socket，只发头）
    try:
        size = 3 * 1024 * 1024
        s = socket.create_connection((HOST, PORT), timeout=20)
        s.sendall(("POST /api/chat HTTP/1.1\r\nHost: %s:%d\r\n"
                   "Content-Type: application/json\r\nContent-Length: %d\r\n"
                   "Connection: close\r\n\r\n" % (HOST, PORT, size)).encode())
        data = b""
        while True:
            ch = s.recv(8192)
            if not ch:
                break
            data += ch
        s.close()
        head, _, body = data.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n")[0].decode("latin1")
        text = body.decode("utf-8", "replace")
        rec("D4", "API", "原始 socket：Content-Length=3MB 的 /api/chat",
            "413；请求体过大（不读入内存）",
            " 413 " in status_line and "过大" in text,
            "%s | %s" % (status_line, trunc(text, 200)), 0)
        save_response("D4", {"status": 413 if " 413 " in status_line else 0,
                             "ms": 0, "headers": {}, "text": text, "json": None})
    except Exception as e:  # noqa: BLE001
        rec("D4", "API", "原始 socket：Content-Length=3MB 的 /api/chat", "413",
            False, "异常 %s: %s" % (type(e).__name__, e), 0)

    # D5 不存在的 db（选择器传非法库名应被忽略/回退，不 500）
    sid, _ = new_session(boss, "QA-D-边界")
    r = ask(boss, "excel_import 库里每个城市的订单数", db="no_such_db", sid=sid,
            cid="D5-bad-db")
    js = r["json"] or {}
    rows = ((js.get("envelope") or {}).get("data") or {}).get("rows") or []
    # B1 的指标口径是「已付状态订单」=16 行；此处同义问题走缓存/LLM 路径，
    # 若返回 20 行（全部订单）说明两条路径口径不一致（同一问题两个数字）。
    mrow = re.search(r"共 \*\*(\d+)\*\* 行", js.get("answer") or "")
    rows_n = int(mrow.group(1)) if mrow else len(rows)
    rec("D5", "E2E", 'POST /api/chat {"db":"no_such_db","text":"excel_import 库里每个城市的订单数"}',
        "非法库名应被忽略；且同一问题两路径口径一致（B1 指标口径=16 行）",
        r["status"] == 200 and js.get("ok") is True and rows_n == 16,
        "status=%s ok=%s 路径=%s rows=%d（B1 指标口径=16）answer=%s"
        % (r["status"], js.get("ok"),
           "cache" if js.get("cache_hit") else (js.get("path") or js.get("sql_source")),
           rows_n, trunc(js.get("answer"), 180)), r["ms"],
        note="实测走缓存返回 20 行（COUNT(*) 全量），与指标口径 16 不一致")

    # D6 不存在的会话 id：GET
    r = http("GET", "/api/sessions/s_never_existed_qa", cookie=boss)
    jj = r["json"] or {}
    rec("D6", "API", "GET /api/sessions/s_never_existed_qa（boss）",
        "200 空消息列表（或 404）；不 500",
        r["status"] in (200, 404) and (jj.get("messages") == []
                                       if r["status"] == 200 else True),
        "status=%s messages=%s" % (r["status"], len(jj.get("messages") or [])),
        r["ms"])

    # D7 DELETE 不存在的会话
    r = http("DELETE", "/api/sessions/s_never_existed_qa", cookie=boss)
    jj = r["json"] or {}
    rec("D7", "API", "DELETE /api/sessions/s_never_existed_qa",
        "应体现不存在（404 或 ok=false）；实测若 200/ok=true 记为缺陷",
        r["status"] == 404 or jj.get("ok") is False,
        "status=%s body=%s" % (r["status"], trunc(jj)), r["ms"])

    # D8 无写权限角色调用 dml（并在请求体冒充 boss）
    # D8 用口语「加个备注」：按产品设计应由确定性规则直接拒绝（0 LLM）。
    remark0, _ = remark_now()
    r = http("POST", "/api/chat",
             body={"text": "给订单 3001 加个备注：QA越权-不应落库",
                   "user_id": "u_boss"}, cookie=analyst)
    js = r["json"] or {}
    remark1, _ = remark_now()
    rec("D8", "API", "analyst POST /api/chat 写意图(加个备注) + user_id=u_boss 冒充",
        "0 LLM 确定性拒绝：ok=false；denied；reason=no_write_permission；数据库未改动",
        js.get("ok") is False and js.get("denied") is True
        and js.get("reason") == "no_write_permission"
        and (js.get("llm_hops") or 0) == 0
        and (remark1 or "").count("QA越权-不应落库") == 0,
        "status=%s ok=%s denied=%s reason=%s hop=%s answer=%s 数据库未变=%s"
        % (r["status"], js.get("ok"), js.get("denied"), js.get("reason"),
           js.get("llm_hops"), trunc(js.get("answer"), 180),
           (remark1 or "").count("QA越权-不应落库") == 0), r["ms"],
        note="WRITE_PHRASES 有「加备注」无「加个备注」，口语漏判后交给 LLM 兜底")

    # D8b 同一意图换「加备注」说法：确定性拒绝应生效（0 LLM）
    r2 = http("POST", "/api/chat",
              body={"text": "给订单 3001 加备注：QA越权-不应落库",
                    "user_id": "u_boss"}, cookie=analyst)
    j2 = r2["json"] or {}
    remark2, _ = remark_now()
    rec("D8b", "API", "analyst POST /api/chat 写意图(加备注) + user_id=u_boss 冒充",
        "0 LLM 确定性拒绝：denied；reason=no_write_permission；数据库未改动",
        j2.get("ok") is False and j2.get("denied") is True
        and j2.get("reason") == "no_write_permission"
        and (j2.get("llm_hops") or 0) == 0
        and (remark2 or "").count("QA越权-不应落库") == 0,
        "status=%s ok=%s denied=%s reason=%s hop=%s answer=%s"
        % (r2["status"], j2.get("ok"), j2.get("denied"), j2.get("reason"),
           j2.get("llm_hops"), trunc(j2.get("answer"), 180)), r2["ms"])

    # D9 /api/audit 权限（4 角色）
    perm = {}
    for role, ck in (("boss", boss), ("analyst", analyst), ("cs", cs)):
        rr = http("GET", "/api/audit", cookie=ck)
        perm[role] = rr["status"]
    _, ops = demo_login("ops")
    perm["ops"] = http("GET", "/api/audit", cookie=ops)["status"]
    rec("D9", "API", "GET /api/audit 4 角色",
        "boss/ops=200；analyst/cs=403", perm.get("boss") == 200
        and perm.get("ops") == 200 and perm.get("analyst") == 403
        and perm.get("cs") == 403, json.dumps(perm, ensure_ascii=False), 0)

    # D10 导出 md / jsonl（用 B1 的真实会话）
    sid_b1 = st.get("b1_sid")
    if sid_b1:
        rmd = http("GET", "/api/sessions/%s/export?format=md" % sid_b1, cookie=boss)
        md_ok = rmd["status"] == 200 and "markdown" in \
            (rmd["headers"].get("Content-Type") or "") and len(rmd["text"]) > 20
        rec("D10a", "API", "GET /api/sessions/<b1>/export?format=md",
            "200 text/markdown；内容非空；带 Content-Disposition",
            md_ok and "attachment" in (rmd["headers"].get("Content-Disposition") or ""),
            "status=%s ct=%s bytes=%d disp=%s"
            % (rmd["status"], rmd["headers"].get("Content-Type"),
               len(rmd["text"]), bool(rmd["headers"].get("Content-Disposition"))),
            rmd["ms"])
        with open(os.path.join(OUT, "export_b1.md"), "w", encoding="utf-8") as f:
            f.write(rmd["text"])

        rjl = http("GET", "/api/sessions/%s/export?format=jsonl" % sid_b1, cookie=boss)
        lines = [x for x in rjl["text"].splitlines() if x.strip()]
        parsed = 0
        for ln in lines:
            try:
                json.loads(ln)
                parsed += 1
            except Exception:  # noqa: BLE001
                pass
        rec("D10b", "API", "GET /api/sessions/<b1>/export?format=jsonl",
            "200 application/x-ndjson；每行可解析 JSON",
            rjl["status"] == 200 and "ndjson" in
            (rjl["headers"].get("Content-Type") or "")
            and len(lines) > 0 and parsed == len(lines),
            "status=%s ct=%s lines=%d parsed=%d"
            % (rjl["status"], rjl["headers"].get("Content-Type"), len(lines), parsed),
            rjl["ms"])
        with open(os.path.join(OUT, "export_b1.jsonl"), "w", encoding="utf-8") as f:
            f.write(rjl["text"])

        rtr = http("GET", "/api/sessions/%s/traces" % sid_b1, cookie=boss)
        rec("D10c", "API", "GET /api/sessions/<b1>/traces",
            "200；traces 为该会话轮次轨迹（≥1 条）",
            rtr["status"] == 200 and len((rtr["json"] or {}).get("traces") or []) >= 1,
            "status=%s traces=%d"
            % (rtr["status"], len((rtr["json"] or {}).get("traces") or [])),
            rtr["ms"])

        # D11 其他角色导出 boss 会话 -> 403
        r = http("GET", "/api/sessions/%s/export?format=md" % sid_b1, cookie=analyst)
        rec("D11", "API", "analyst 导出 boss 会话",
            "403；无权访问该会话", r["status"] == 403,
            "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

        # D12 其他角色在 boss 会话里发消息 -> 403（不发 LLM）
        r = http("POST", "/api/chat", body={"session_id": sid_b1, "text": "hi"},
                 cookie=analyst)
        rec("D12", "API", "analyst 在 boss 会话发消息",
            "403；无权访问该会话", r["status"] == 403,
            "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

        # D13 pending 不跨用户泄露
        r = http("GET", "/api/pending?session_id=%s" % sid_b1, cookie=analyst)
        rec("D13", "API", "analyst GET boss 会话的 /api/pending",
            "返回空列表（不泄露别人有无待确认）",
            (r["json"] or {}).get("pending") == [],
            "status=%s pending=%s" % (r["status"],
                                      (r["json"] or {}).get("pending")), r["ms"])
    else:
        rec("D10a", "API", "导出 md", "B1 会话 id 缺失（状态文件丢失）", False, "未执行", 0)

    # D14 越权删除别人会话
    spoof = http("POST", "/api/sessions", body={"title": "QA-D-cs-own"},
                 cookie=cs)["json"]
    sid_cs = spoof.get("session_id")
    r = http("DELETE", "/api/sessions/%s" % sid_cs, cookie=boss)
    rec("D14", "API", "boss DELETE cs 的会话",
        "boss 可删（boss 视为审计视角）或 403；只要不 500 且行为明确",
        r["status"] in (200, 403),
        "status=%s body=%s" % (r["status"], trunc(r["json"])), r["ms"])

    # D15 未登录导出
    r = http("GET", "/api/sessions/%s/export?format=md" % (sid_b1 or "s_x"))
    rec("D15", "API", "未登录导出会话", "401；login_required",
        r["status"] == 401, "status=%s" % r["status"], r["ms"])

    # D16 会话标题超长 / 特殊字符
    r = http("POST", "/api/sessions", body={"title": "<script>alert(1)</script>"},
             cookie=boss)
    jj = r["json"] or {}
    rec("D16", "API", "POST /api/sessions title 含 HTML/JS",
        "200 存储；前端必须转义（XSS 由前端 index.html 检查）",
        r["status"] == 200 and bool(jj.get("session_id")),
        "status=%s sid=%s" % (r["status"], jj.get("session_id")), r["ms"])

    save_phase("D")


# ================================================================== E
def _run_cli(args, stdin_text=None, timeout=180):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    t0 = time.time()
    p = subprocess.run([PY, "-m"] + args, cwd=ROOT,
                       input=(stdin_text.encode("utf-8") if stdin_text is not None
                              else None),
                       capture_output=True, timeout=timeout, env=env)
    ms = int((time.time() - t0) * 1000)
    out = p.stdout.decode("utf-8", "replace").strip()
    errout = p.stderr.decode("utf-8", "replace").strip()
    js = None
    try:
        js = json.loads(out) if out else None
    except Exception:  # noqa: BLE001
        pass
    return {"rc": p.returncode, "stdout": out, "stderr": errout, "json": js, "ms": ms}


def _cli_case(cid, args, stdin_text, expect_rc, check, expect_text, cid_save=None):
    try:
        r = _run_cli(args, stdin_text)
    except subprocess.TimeoutExpired:
        rec(cid, "CLI", "python -m " + " ".join(args), expect_text,
            False, "超时（>180s）", 0)
        return None
    ok = (r["rc"] == expect_rc) and check(r)
    rec(cid, "CLI", "python -m " + " ".join(args)
        + (("   <<< stdin=%s" % trunc(stdin_text, 80)) if stdin_text else ""),
        expect_text, ok,
        "rc=%s stdout=%s stderr=%s" % (r["rc"], trunc(r["stdout"], 400),
                                       trunc(r["stderr"], 200)), r["ms"])
    if cid_save:
        with open(os.path.join(RESP_DIR, cid_save + ".json"), "w",
                  encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False, indent=1)
    return r


def phase_e():
    _mkdirs()
    valid = '{"db":"excel_import","question":"每个城市的订单数"}'

    _cli_case("E01", ["plugins.nl2s.cli", "describe"], None, 0,
              lambda r: (r["json"] or {}).get("name") == "nl2s"
              and "params" in (r["json"] or {}),
              "rc=0；stdout 单行 JSON manifest（name=nl2s，含 params）",
              cid_save="E01-describe")

    _cli_case("E02", ["plugins.nl2s.cli", "run", "--params", valid], None, 0,
              lambda r: (r["json"] or {}).get("ok") is True
              and (((r["json"] or {}).get("data") or {}).get("path") == "metric")
              and (((r["json"] or {}).get("data") or {}).get("row_count") == 16)
              and ((((r["json"] or {}).get("data") or {}).get("gen_ms")) == 0),
              "rc=0；ok=true；path=metric；row_count=16（指标口径=已付状态订单；gen_ms=0 不调 LLM）",
              cid_save="E02-run-params")

    _cli_case("E03", ["plugins.nl2s.cli", "run", "--stdin"], valid, 0,
              lambda r: (r["json"] or {}).get("ok") is True
              and (((r["json"] or {}).get("data") or {}).get("path") == "metric"),
              "rc=0；stdin 传入参数成功；path=metric",
              cid_save="E03-run-stdin")

    _cli_case("E04", ["plugins.nl2s.cli", "run", "--params", "{db: bad json"], None,
              2,
              lambda r: (r["json"] or {}).get("ok") is False
              and ((r["json"] or {}).get("error") or {}).get("code") == "BAD_PARAMS",
              "rc=2；ok=false；error.code=BAD_PARAMS（坏 JSON）",
              cid_save="E04-bad-json")

    _cli_case("E05", ["plugins.nl2s.cli", "run", "--params",
                      '{"db":"excel_import"}'], None, 2,
              lambda r: ((r["json"] or {}).get("error") or {}).get("code")
              == "BAD_PARAMS",
              "rc=2；缺 question -> BAD_PARAMS", cid_save="E05-missing-param")

    _cli_case("E06", ["plugins.nl2s.cli", "run", "--params",
                      '{"db":"no_such_db","question":"每个城市的订单数"}'],
              None, 3,
              lambda r: ((r["json"] or {}).get("error") or {}).get("code")
              == "NO_SCHEMA_FOUND",
              "rc=3；不存在库 -> NO_SCHEMA_FOUND（运行错误退 3，不调 LLM）",
              cid_save="E06-bad-db")

    _cli_case("E07", ["plugins.nl2s.cli", "bogus-command"], None, 2,
              lambda r: r["stdout"] == "",
              "rc=2；未知命令，stdout 为空", cid_save="E07-bogus-cmd")

    _cli_case("E08", ["plugins.nl2s.cli"], None, 0,
              lambda r: "用法" in (r["stderr"] + r["stdout"]),
              "rc=0；无参数打印用法", cid_save="E08-help")

    _cli_case("E09", ["plugins.dml.cli", "describe"], None, 0,
              lambda r: (r["json"] or {}).get("name") == "dml"
              and len((r["json"] or {}).get("options") or []) == 5,
              "rc=0；manifest 含 5 个模板 options", cid_save="E09-dml-describe")

    dry = ('{"db":"excel_import","task":"order_remark_append",'
           '"params":{"order_id":3001,"remark":"CLI预演不应落库"}}')
    _cli_case("E10", ["plugins.dml.cli", "run", "--params", dry], None, 0,
              lambda r: (r["json"] or {}).get("ok") is True
              and (((r["json"] or {}).get("data") or {}).get("dry_run") is True
                   or ((r["json"] or {}).get("data") or {}).get("would_affect") == 1),
              "rc=0；默认 dry_run=true 只预演（不落库）",
              cid_save="E10-dml-dryrun")
    remark_c, _ = remark_now()
    rec("E10b", "DB", "CLI 预演后核对 remark",
        "预演不写库：CLI预演不应落库 出现 0 次",
        (remark_c or "").count("CLI预演不应落库") == 0,
        "出现次数=%d" % (remark_c or "").count("CLI预演不应落库"), 0)

    for pkg in ("e2s", "kb"):
        _cli_case("E11-" + pkg, ["plugins.%s.cli" % pkg, "describe"], None, 0,
                  lambda r, pkg=pkg: (r["json"] or {}).get("name") == pkg,
                  "rc=0；manifest name=%s" % pkg)

    # 契约：stdout 只有一行 JSON（成功路径）
    r = _run_cli(["plugins.nl2s.cli", "run", "--params", valid])
    lines = [x for x in r["stdout"].splitlines() if x.strip()]
    rec("E12", "CLI", "python -m plugins.nl2s.cli run --params ... | stdout 行数",
        "成功路径 stdout 只输出一行 JSON（契约）", len(lines) == 1,
        "stdout 行数=%d" % len(lines), r["ms"])

    # E13 乐观锁预演：expect_status 与当前状态不符 -> would_affect=0（不写库）
    ship = ('{"db":"excel_import","task":"order_ship","params":'
            '{"order_id":3001,"to_status":"shipped","expect_status":"paid"}}')
    _cli_case("E13", ["plugins.dml.cli", "run", "--params", ship], None, 0,
              lambda r: (r["json"] or {}).get("ok") is True
              and (((r["json"] or {}).get("data") or {}).get("would_affect") == 0),
              "rc=0；乐观锁 WHERE 命中 0 行（would_affect=0，只预演不写）",
              cid_save="E13-dml-optimistic-lock")

    # E14 未知模板 -> 明确 BAD_PARAMS 非 0 退出码
    _cli_case("E14", ["plugins.dml.cli", "run", "--params",
                       '{"db":"excel_import","task":"no_such_task","params":{}}'],
              None, 2,
              lambda r: ((r["json"] or {}).get("error") or {}).get("code")
              == "BAD_PARAMS",
              "rc=2；未知模板 -> BAD_PARAMS", cid_save="E14-dml-unknown-task")

    # E15 注入文本只作为 :remark 参数绑定，不写库、表完好
    inj = ('{"db":"excel_import","task":"order_remark_append","params":'
           '{"order_id":3001,"remark":"'"'"'; DROP TABLE 04_fact_order; --"}}')
    _cli_case("E15", ["plugins.dml.cli", "run", "--params", inj], None, 0,
              lambda r: (r["json"] or {}).get("ok") is True
              and (((r["json"] or {}).get("data") or {}).get("would_affect") == 1)
              and ":remark" in ((((r["json"] or {}).get("data") or {}).get("sql")) or ""),
              "rc=0；注入文本只作为 :remark 绑定（SQL 用占位符），预演 would_affect=1",
              cid_save="E15-dml-injection")
    try:
        rows_c, _, _err = db_select("SELECT COUNT(*) AS c FROM 04_fact_order",
                                    "excel_import", 5)
        cnt = (rows_c or [{}])[0].get("c") if rows_c else None
    except Exception:  # noqa: BLE001
        cnt = None
    rec("E15b", "DB", "注入预演后核对 04_fact_order 行数",
        "表完好（20 行）", cnt == 20,
        "行数=%s" % cnt, 0)

    save_phase("E")


# ================================================================== F
def phase_f():
    _mkdirs()
    r = http("GET", "/")
    html = r["text"]
    rec("F01", "API", "GET /（登录页）",
        "200；HTML；体积正常（>10KB）；无服务端错误", r["status"] == 200
        and "<html" in html.lower() and len(html) > 10000,
        "status=%s bytes=%d" % (r["status"], len(html.encode("utf-8"))), r["ms"])
    with open(os.path.join(OUT, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)

    # 关键接口引用
    needed = ["/api/chat", "/api/login/demo", "/api/login",
              "/api/confirm/", "/api/cancel/", "/api/sessions"]
    missing = [x for x in needed if x not in html]
    rec("F02", "API", "前端页面引用关键接口",
        "index.html 含 chat/login/confirm/cancel/sessions 接口调用",
        not missing, "缺失=%s" % missing, 0)
    rec("F02b", "API", "前端是否调用 /api/pending 恢复待确认卡片",
        "刷新页面后应从 /api/pending 恢复 PENDING 卡片（README 称闸门已落库）",
        "/api/pending" in html,
        "index.html 中 %s" % ("有 /api/pending" if "/api/pending" in html
                               else "无 /api/pending 调用（仅内联渲染 chat 响应里的卡片）"),
        0, note="服务端 /api/pending 实测可用（见 C2c/C5/D13）")

    # 抽出内联 <script> 用 node --check 检查语法
    chunks, externals = [], []
    for m in re.finditer(r"<script([^>]*)>(.*?)</script>", html, re.S | re.I):
        attrs, body = m.group(1), m.group(2)
        src = re.search(r"""\bsrc\s*=\s*["']([^"']+)["']""", attrs, re.I)
        if src:
            externals.append(src.group(1))
        elif body.strip():
            chunks.append(body)
    node = "node"
    results = []
    for i, body in enumerate(chunks):
        p = os.path.join(TMP_DIR, "inline_%d.js" % i)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        try:
            pr = subprocess.run([node, "--check", p], capture_output=True, timeout=60)
            results.append((i, pr.returncode == 0,
                            pr.stderr.decode("utf-8", "replace")[:300]))
        except Exception as e:  # noqa: BLE001
            results.append((i, False, "node 不可用/异常：%s" % e))
    bad = [x for x in results if not x[1]]
    rec("F03", "API", "node --check 内联 <script>（%d 段）" % len(chunks),
        "全部语法通过（0 个 SyntaxError）", bool(chunks) and not bad,
        "内联段数=%d 失败=%s" % (len(chunks),
                                [(x[0], x[2]) for x in bad]), 0)

    # 外部脚本也检查（若存在）
    ext_bad = []
    for src in externals:
        if not src.startswith("/"):
            ext_bad.append((src, "非站内绝对路径，无法检查"))
            continue
        rr = http("GET", src)
        if rr["status"] != 200:
            ext_bad.append((src, "HTTP %s" % rr["status"]))
            continue
        p = os.path.join(TMP_DIR, "ext_" + re.sub(r"\W+", "_", src.strip("/")) + ".js")
        with open(p, "w", encoding="utf-8") as f:
            f.write(rr["text"])
        pr = subprocess.run([node, "--check", p], capture_output=True, timeout=60)
        if pr.returncode != 0:
            ext_bad.append((src, pr.stderr.decode("utf-8", "replace")[:200]))
    rec("F04", "API", "外部 <script src> 检查（%d 个）" % len(externals),
        "无外部依赖或全部 200 且语法通过", not ext_bad,
        "externals=%s bad=%s" % (externals, ext_bad), 0)

    # 前端 XSS 转义检查：是否存在 innerHTML 直接拼用户输入的可疑模式
    risky = []
    for pat in ("innerHTML = text", "innerHTML=text", "innerHTML = content"):
        if pat in html:
            risky.append(pat)
    rec("F05", "API", "前端转义/注入静态检查（innerHTML 直接拼文本）",
        "未发现把用户文本直接赋给 innerHTML 的明显模式（仅静态检查）",
        not risky, "可疑模式=%s" % risky, 0)

    # /quick 书签快捷登录（demo=1 时）
    r = http("GET", "/quick?role=boss")
    sc = r["headers"].get("Set-Cookie") or ""
    rec("F06", "API", "GET /quick?role=boss（demo 快捷登录开启）",
        "302 跳 / 且下发 Cookie", r["status"] == 302
        and (r["headers"].get("Location") or "").endswith("/") and bool(sc),
        "status=%s location=%s cookie=%s"
        % (r["status"], r["headers"].get("Location"), bool(sc)), r["ms"])

    r = http("GET", "/quick?role=nope")
    rec("F07", "API", "GET /quick?role=nope",
        "302 跳 /?login=1（不签发 Cookie）", r["status"] == 302
        and "login=1" in (r["headers"].get("Location") or "")
        and not (r["headers"].get("Set-Cookie") or ""),
        "status=%s location=%s" % (r["status"], r["headers"].get("Location")),
        r["ms"])

    save_phase("F")


# ================================================================== G
def phase_g():
    _mkdirs()
    r = http("POST", "/api/login/demo", body={"role": "boss"})
    js = r["json"] or {}
    rec("G01", "API", "PLATFORM_DEMO_LOGIN=0 下 POST /api/login/demo",
        "403；demo_disabled=true；错误信息说明快捷登录已关闭",
        r["status"] == 403 and js.get("demo_disabled") is True
        and not cookie_of(r),
        "status=%s body=%s" % (r["status"], trunc(js)), r["ms"])

    r = http("GET", "/quick?role=boss")
    rec("G02", "API", "PLATFORM_DEMO_LOGIN=0 下 GET /quick?role=boss",
        "302 跳 /?login=1；不签发 Cookie", r["status"] == 302
        and "login=1" in (r["headers"].get("Location") or "")
        and not (r["headers"].get("Set-Cookie") or ""),
        "status=%s location=%s" % (r["status"], r["headers"].get("Location")),
        r["ms"])

    r, ck = password_login("u_boss")
    rec("G03", "API", "PLATFORM_DEMO_LOGIN=0 下口令登录",
        "200；ok=true（关闭快捷登录不影响口令登录）",
        bool(r) and r["status"] == 200 and (r["json"] or {}).get("ok") is True and bool(ck),
        "status=%s ok=%s cookie=%s"
        % (r["status"] if r else "-", (r["json"] or {}).get("ok") if r else None,
           bool(ck)), r["ms"] if r else 0)

    r = http("GET", "/api/health")
    rec("G04", "API", "PLATFORM_DEMO_LOGIN=0 下 GET /api/health",
        "200；探活不受影响", r["status"] == 200,
        "status=%s" % r["status"], r["ms"])
    save_phase("G")


PHASES = {"phase_a": phase_a, "phase_b": phase_b, "phase_c": phase_c,
          "phase_d": phase_d, "phase_e": phase_e, "phase_f": phase_f,
          "phase_g": phase_g}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in PHASES:
        print(__doc__)
        return 2
    _mkdirs()
    PHASES[sys.argv[1]]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
