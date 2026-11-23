# -*- coding: utf-8 -*-
"""FastAPI 迁移冒烟测试（stdlib only，不依赖 pytest/httpx）。

用法：
    python platform_fastapi/scripts/smoke_test.py

它会在临时目录里起一个独立服务（demo 后端、随机端口），跑完自动清理。
覆盖：鉴权矩阵、契约形状、CSRF、/quick、改密、六个原 501 端点的接线、
demo 落库、SSE 首字节与事件序列。

注意：上传成功用例不在这里跑——`UPLOAD_ROOT` 仍指向仓库 data/uploads，
冒烟脚本只测"坏扩展名 400"这种不会落盘的路径。
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]      # platform_fastapi/
BASE = ""
FAILS: list[str] = []
PASSES = 0


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSES
    if cond:
        PASSES += 1
        print(f"PASS  {name}")
    else:
        FAILS.append(f"{name}: {detail}")
        print(f"FAIL  {name}  {detail}")


def req(opener, method: str, path: str, payload=None, headers=None,
        timeout: float = 15.0):
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    r = urllib.request.Request(BASE + path, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with opener.open(r, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


def body_json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def login(role: str):
    jar = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    status, raw, _ = req(opener, "POST", "/api/login/demo", {"role": role})
    data = body_json(raw)
    if status != 200 or not data.get("ok") or not data.get("demo"):
        raise RuntimeError(f"login/demo {role} failed: {status} {data}")
    return opener, jar


def raw_http(method: str, path: str, headers: dict, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read(), dict(resp.getheaders())
    finally:
        conn.close()


def wait_ready(proc: subprocess.Popen, timeout: float = 40.0,
               log_path: str | None = None) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            out = ""
            if log_path:
                try:
                    with open(log_path, encoding="utf-8", errors="replace") as f:
                        out = f.read()[-4000:]
                except OSError:
                    pass
            raise RuntimeError("server exited early:\n" + out)
        try:
            with urllib.request.urlopen(BASE + "/api/health", timeout=1) as r:
                if r.status == 200:
                    return
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    raise RuntimeError("server not ready in time")


def main() -> int:
    global BASE, PORT
    PORT = free_port()
    BASE = f"http://127.0.0.1:{PORT}"
    tmp = tempfile.mkdtemp(prefix="fapi_smoke_")
    # 服务端日志落文件，不用 PIPE：本脚本全程不读 stdout，uvicorn 的访问日志
    # 攒满管道缓冲区（Windows 约 4~8KB）后服务端会阻塞在写日志上，下一个请求
    # 就永远等不到响应。42 项时正好跨过这个阈值，才暴露出来——这不是业务问题。
    log_path = os.path.join(tmp, "server.log")
    log_f = open(log_path, "w+", encoding="utf-8", errors="replace")
    env = os.environ.copy()
    env.update({
        "PLATFORM_HOST": "127.0.0.1",
        "PLATFORM_PORT": str(PORT),
        "PLATFORM_DATA_DIR": os.path.join(tmp, "data"),
        "PLATFORM_TRANSCRIPT_DIR": os.path.join(tmp, "tx"),
        "PLATFORM_CHAT_BACKEND": "demo",
        "PLATFORM_DEMO_LOGIN": "1",
    })
    proc = subprocess.Popen(
        [sys.executable, "run.py"], cwd=str(ROOT), env=env,
        stdout=log_f, stderr=subprocess.STDOUT)
    try:
        wait_ready(proc, log_path=log_path)

        # ---------------- 鉴权矩阵 ----------------
        anon = urllib.request.build_opener()
        status, raw, _ = req(anon, "GET", "/api/sessions")
        check("匿名 /api/sessions = 401", status == 401, str(status))
        status, raw, _ = req(anon, "GET", "/api/stats/questions")
        check("匿名 /api/stats/questions = 401", status == 401, str(status))

        boss, boss_jar = login("boss")
        analyst, _ = login("analyst")
        ops, _ = login("ops")
        cs, _ = login("cs")

        status, _, _ = req(analyst, "GET", "/api/audit/writes")
        check("analyst /api/audit/writes = 403", status == 403, str(status))
        status, _, _ = req(ops, "GET", "/api/audit/writes")
        check("ops /api/audit/writes = 200", status == 200, str(status))
        status, _, _ = req(ops, "GET", "/api/learning/pending")
        check("ops /api/learning/pending = 200", status == 200, str(status))
        status, _, _ = req(analyst, "GET", "/api/stats/questions")
        check("analyst /api/stats/questions = 200", status == 200, str(status))
        status, _, _ = req(ops, "GET", "/api/stats/summary")
        check("ops /api/stats/summary = 403", status == 403, str(status))
        status, _, _ = req(analyst, "GET", "/api/audit")
        check("analyst /api/audit = 403", status == 403, str(status))

        # ---------------- 契约形状 ----------------
        status, raw, _ = req(boss, "GET", "/api/pending?session_id=s_none")
        data = body_json(raw)
        check("/api/pending 有 pending 键", status == 200 and "pending" in data,
              f"{status} {data}")
        status, raw, _ = req(boss, "GET", "/api/kb/patterns")
        data = body_json(raw)
        check("/api/kb/patterns 有 items 键", status == 200 and "items" in data,
              f"{status} {data}")

        status, raw, _ = req(boss, "POST", "/api/saved", {
            "title": "smoke", "db": "d", "sql": "select 1", "question": "q"})
        data = body_json(raw)
        check("POST /api/saved = 200", status == 200 and data.get("ok"), str(status))
        qid = data.get("id")
        status, raw, _ = req(boss, "GET", "/api/saved")
        items = body_json(raw).get("items") or []
        check("GET /api/saved 能看到新记录", any(str(x.get("id")) == str(qid)
                                                  for x in items), str(items))
        status, _, _ = req(analyst, "POST", "/api/saved", {"title": "x"})
        check("analyst POST /api/saved = 403", status == 403, str(status))
        status, _, _ = req(analyst, "DELETE", f"/api/saved/{qid}")
        check("analyst DELETE /api/saved = 403", status == 403, str(status))
        status, _, _ = req(boss, "DELETE", f"/api/saved/{qid}")
        check("boss DELETE /api/saved = 200", status == 200, str(status))

        # ---------------- CSRF ----------------
        evil = {"Origin": f"http://evil.example"}
        status, raw, _ = req(boss, "POST", "/api/chat", {"text": "x"}, evil)
        check("跨站 POST = 403", status == 403, f"{status} {body_json(raw)}")
        status, _, _ = req(boss, "POST", "/api/chat", {"text": "x"},
                           {"Sec-Fetch-Site": "cross-site"})
        check("Sec-Fetch-Site cross-site = 403", status == 403, str(status))
        status, _, _ = req(boss, "POST", "/api/chat", {"text": "x"},
                           {"Origin": BASE})
        check("同源 POST = 200", status == 200, str(status))

        # ---------------- /quick ----------------
        status, _, headers = raw_http("GET", "/quick?role=boss",
                                      {"Host": "evil.example"})
        check("/quick 坏 Host 拒绝", status in (302, 307) and
              headers.get("location") == "/?login=1" and
              "set-cookie" not in headers, f"{status} {headers}")
        status, _, headers = raw_http("GET", "/quick?role=boss",
                                      {"Host": f"127.0.0.1:{PORT}"})
        check("/quick 本机 Host 发 Cookie", status in (302, 307) and
              headers.get("location") == "/" and "set-cookie" in headers,
              f"{status} {list(headers)}")
        status, _, headers = raw_http("GET", "/quick?role=boss",
                                      {"Host": f"127.0.0.1:{PORT}",
                                       "Sec-Fetch-Site": "cross-site"})
        check("/quick 跨站拒绝", status in (302, 307) and
              headers.get("location") == "/?login=1", f"{status} {headers}")

        # ---------------- 原 501 端点已接线 ----------------
        status, raw, _ = req(boss, "GET", "/api/knowledge/stats")
        data = body_json(raw)
        check("/api/knowledge/stats = 200", status == 200 and "items" in data,
              f"{status} {data}")
        status, raw, _ = req(boss, "POST", "/api/import/preview", {"batch": "bad"})
        check("/api/import/preview 坏批次 = 400", status == 400,
              f"{status} {body_json(raw)}")
        status, raw, _ = req(boss, "POST", "/api/import/commit",
                             {"batch": "bad", "db": "x"})
        check("/api/import/commit 坏批次 = 400", status == 400,
              f"{status} {body_json(raw)}")
        status, raw, _ = req(boss, "POST", "/api/knowledge/rebuild",
                             {"db": "bad name!"})
        check("/api/knowledge/rebuild 坏库名 = 400", status == 400,
              f"{status} {body_json(raw)}")
        status, raw, _ = req(boss, "POST", "/api/learning/approve",
                             {"card_id": 999999, "decision": "approve"})
        check("/api/learning/approve 坏卡 = 409", status == 409,
              f"{status} {body_json(raw)}")
        # 回退/流水：新增端点也要有契约覆盖，否则 37 项全绿也证明不了它们通
        status, raw, _ = req(boss, "POST", "/api/learning/rollback", {})
        check("/api/learning/rollback 缺参 = 400", status == 400,
              f"{status} {body_json(raw)}")
        status, raw, _ = req(boss, "POST", "/api/learning/rollback",
                             {"batch_id": "___smoke_no_batch___"})
        check("/api/learning/rollback 不存在 = 409", status == 409,
              f"{status} {body_json(raw)}")
        status, raw, _ = req(boss, "POST", "/api/learning/withdraw",
                             {"card_id": 999999})
        check("/api/learning/withdraw 坏卡 = 404", status == 404,
              f"{status} {body_json(raw)}")
        status, raw, _ = req(analyst, "POST", "/api/learning/withdraw",
                             {"card_id": 1})
        check("/api/learning/withdraw 角色 403", status == 403,
              f"{status} {body_json(raw)}")
        status, raw, _ = req(boss, "GET", "/api/learning/confirmed")
        check("/api/learning/confirmed = 200 且带 items", status == 200
              and isinstance(body_json(raw).get("items"), list),
              f"{status} {body_json(raw)}")
        status, _, _ = req(analyst, "GET", "/api/learning/confirmed")
        check("/api/learning/confirmed 角色 403", status == 403, str(status))
        status, raw, _ = req(boss, "GET", "/api/learning/changes?limit=1")
        check("/api/learning/changes = 200 且带 items", status == 200
              and isinstance(body_json(raw).get("items"), list),
              f"{status} {body_json(raw)}")
        status, raw, _ = req(boss, "POST", "/api/kb/promote",
                             {"question": "___smoke_no_sql___", "db": "excel_import"})
        check("/api/kb/promote 无 SQL = 400", status == 400,
              f"{status} {body_json(raw)}")

        # ---------------- 上传坏扩展名（不落盘） ----------------
        r = urllib.request.Request(
            BASE + "/api/import/upload?name=bad.txt", data=b"x", method="POST")
        r.add_header("Content-Type", "application/octet-stream")
        try:
            with boss.open(r, timeout=10) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        check("上传坏扩展名 = 400", status == 400,
              f"{status} {body_json(raw)}")

        # ---------------- 改密契约 ----------------
        # 先测不一致：成功改密会清掉当前会话（旧语义），之后就没 Cookie 了
        status, _, _ = req(cs, "POST", "/api/password",
                           {"new_password": "abcdef", "confirm": "xxxxxx"})
        check("改密 confirm 不一致 = 400", status == 400, str(status))
        status, raw, _ = req(cs, "POST", "/api/password",
                             {"new_password": "abcdef", "confirm": "abcdef"})
        check("改密带 confirm = 200", status == 200 and body_json(raw).get("ok"),
              f"{status} {body_json(raw)}")

        # ---------------- demo 落库 ----------------
        status, raw, _ = req(boss, "POST", "/api/sessions", {"title": "smoke"})
        sid = body_json(raw).get("session_id")
        status, raw, _ = req(boss, "POST", "/api/chat",
                             {"session_id": sid, "text": "每个城市订单数"})
        data = body_json(raw)
        check("demo /api/chat = 200", status == 200 and data.get("answer"),
              f"{status} {data}")
        status, raw, _ = req(boss, "GET", f"/api/sessions/{sid}")
        msgs = body_json(raw).get("messages") or []
        check("demo 落 user+assistant 消息", len(msgs) >= 2, str(msgs))
        status, raw, _ = req(boss, "GET", f"/api/sessions/{sid}/traces")
        traces = body_json(raw).get("traces") or []
        check("demo 落 trace", len(traces) >= 1, str(traces))

        # ---------------- 会话标题 ----------------
        status, raw, _ = req(boss, "GET", "/api/sessions")
        titles = {s.get("id"): s.get("title")
                  for s in body_json(raw).get("sessions") or []}
        check("显式标题不被首条查询覆盖", titles.get(sid) == "smoke",
              str(titles.get(sid)))
        status, raw, _ = req(boss, "POST", "/api/sessions", {})
        sid2 = body_json(raw).get("session_id")
        status, raw, _ = req(boss, "POST", "/api/chat",
                             {"session_id": sid2, "text": "厦门有多少订单"})
        check("自动命名 /api/chat = 200", status == 200,
              f"{status} {body_json(raw)}")
        status, raw, _ = req(boss, "GET", "/api/sessions")
        titles = {s.get("id"): s.get("title")
                  for s in body_json(raw).get("sessions") or []}
        check("会话标题=首条查询", titles.get(sid2) == "厦门有多少订单",
              str(titles.get(sid2)))

        # ---------------- SSE ----------------
        cookies = "; ".join(f"{c.name}={c.value}" for c in boss_jar)
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
        payload = json.dumps({"session_id": sid, "text": "每个城市订单数"},
                             ensure_ascii=False).encode("utf-8")
        t0 = time.monotonic()
        conn.request("POST", "/api/chat/stream", body=payload, headers={
            "Content-Type": "application/json", "Cookie": cookies})
        resp = conn.getresponse()
        first = resp.read(1)
        ttfb = time.monotonic() - t0
        rest = resp.read()
        conn.close()
        text = (first + rest).decode("utf-8", "ignore")
        check("SSE 首字节 < 1.5s", ttfb < 1.5, f"{ttfb:.3f}s")
        check("SSE 有 hello/stage/done",
              "event: hello" in text and "event: stage" in text
              and "event: done" in text, text[:200])

        # ---------------- 参数校验 ----------------
        status, raw, _ = req(boss, "POST", "/api/chat",
                             {"session_id": sid, "text": "x", "user_id": "u_boss"})
        check("多余字段 = 400（不是 422）", status == 400, str(status))
        status, _, _ = req(boss, "POST", "/api/chat",
                           {"session_id": "s_nope", "text": "x"})
        check("不存在会话 = 404", status == 404, str(status))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            proc.kill()
        try:
            log_f.close()
        except Exception:  # noqa: BLE001
            pass
        # 失败时把服务端日志尾部打出来：否则只看到客户端 traceback，无从定位
        if FAILS or sys.exc_info()[0] is not None:
            try:
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    print("---- server log tail ----")
                    print(f.read()[-2000:])
            except OSError:
                pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("-" * 60)
    print(f"通过 {PASSES} 项，失败 {len(FAILS)} 项")
    for f in FAILS:
        print("  -", f)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
