# -*- coding: utf-8 -*-
"""HTTP 事件接收服务（独立进程，默认 :8801）。

保证入库的机制（不是监控）：
  - 同步 ACK：库写成功才回 200，失败回 503/400，事件源据此重投
  - 幂等：event_id 唯一，重投只生效一次
  - 事务：业务 UPDATE + 状态日志 + 事件台账同成同败

监控端点（只负责发现）：
  GET  /health               存活 + DB 连通
  GET  /stats?minutes=60     成功率/失败数
  GET  /latency?minutes=60   入库延迟 p50/p95/max
  GET  /deadletter           失败事件列表
  GET  /stock                各状态商品汇总
  POST /replay  {"event_id"} 从台账取回原事件重放
  POST /events  <event>      主入库端点
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from db import get_engine
from engine import apply_event, EventError
import monitor

ENGINE = get_engine()
MAX_WORKERS = 16
_SIGNAL = threading.BoundedSemaphore(MAX_WORKERS)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("[recv] " + (fmt % args) + "\n")

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 1024 * 1024:
                return None
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return None

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/health":
                with ENGINE.connect() as c:
                    c.exec_driver_sql("SELECT 1")
                return self._send(200, {"ok": True, "db": "connected"})
            if u.path == "/stats":
                m = int(q.get("minutes", [60])[0])
                return self._send(200, {"ok": True, **monitor.stats(ENGINE, m)})
            if u.path == "/latency":
                m = int(q.get("minutes", [60])[0])
                return self._send(200, {"ok": True, **monitor.latency(ENGINE, m)})
            if u.path == "/deadletter":
                return self._send(200, {"ok": True,
                                        "items": monitor.deadletter(ENGINE)})
            if u.path == "/stock":
                return self._send(200, {"ok": True,
                                        "items": monitor.status_summary(ENGINE)})
            return self._send(404, {"ok": False, "error": "not_found"})
        except Exception as e:
            return self._send(500, {"ok": False, "error": "internal_error",
                                    "message": str(e)[:200]})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/events":
            ev = self._read_json()
            if ev is None:
                return self._send(400, {"ok": False, "error": "bad_request",
                                        "message": "invalid JSON or empty body"})
            try:
                res = apply_event(ENGINE, ev)
            except Exception as e:
                return self._send(503, {"ok": False, "error": "internal_error",
                                        "message": str(e)[:200]})
            if res.get("ok"):
                return self._send(200, res)
            # 业务拒绝：4xx（重投也没用，除非修数据）；系统错误：503（可重投）
            code = 409 if res.get("error") in (
                "invalid_transition", "insufficient_stock", "duplicate", "not_found") else 400
            if res.get("error") == "internal_error":
                code = 503
            return self._send(code, res)

        if u.path == "/replay":
            body = self._read_json() or {}
            eid = body.get("event_id")
            if not eid:
                return self._send(400, {"ok": False, "error": "bad_request"})
            original = monitor.failed_event_payload(ENGINE, eid)
            if not original:
                return self._send(404, {"ok": False, "error": "not_found",
                                        "message": "no failed event with this id"})
            # 重放保持原 event_id → 若上次其实已成功，会因幂等直接返回 duplicate
            ev = {"event_id": eid, "event_type": original["event_type"],
                  "event_time": _now(), "source": original["source"],
                  "payload": original["payload"]}
            res = apply_event(ENGINE, ev)
            if res.get("ok"):
                try:
                    monitor.mark_replayed(ENGINE, eid)
                except Exception as e:  # noqa: BLE001  台账更新失败不改业务结果
                    sys.stderr.write("[recv] mark_replayed failed: %s\n" % e)
            return self._send(200 if res.get("ok") else 409, res)

        return self._send(404, {"ok": False, "error": "not_found"})


def _now():
    import datetime
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class BoundedServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def process_request(self, request, client_address):
        if not _SIGNAL.acquire(blocking=False):
            body = b'{"ok":false,"error":"busy","retry_after":1}'
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Retry-After: 1\r\n"
                    b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                    b"Connection: close\r\n\r\n" + body)
            except Exception:
                pass
            self.shutdown_request(request)
            return
        try:
            ThreadingHTTPServer.process_request(self, request, client_address)
        except Exception:
            _SIGNAL.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            ThreadingHTTPServer.process_request_thread(self, request, client_address)
        finally:
            _SIGNAL.release()


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    port = 8801
    for i, a in enumerate(sys.argv[1:]):
        if a == "--port" and i + 2 < len(sys.argv):
            port = int(sys.argv[i + 2])
    srv = BoundedServer(("127.0.0.1", port), Handler)
    print("=" * 56)
    print("商品流转事件接收服务  http://127.0.0.1:%d" % port)
    print("  POST /events     入库（成功回 200）")
    print("  GET  /health     存活检查")
    print("  GET  /stats      成功率 / 失败数")
    print("  GET  /latency    入库延迟 p50/p95")
    print("  GET  /deadletter 失败事件")
    print("  GET  /stock      各状态商品汇总")
    print("  POST /replay     重放失败事件")
    print("  并发上限: %d" % MAX_WORKERS)
    print("=" * 56)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
        srv.server_close()


if __name__ == "__main__":
    main()
