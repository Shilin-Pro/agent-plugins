# -*- coding: utf-8 -*-
"""统一 API 网关 - Python 客户端（桌面软件 / 服务端脚本 / 事件源通用）。

零第三方依赖，只用标准库。封装了：
  - API Key 鉴权（自动带 X-API-Key）
  - 统一信封解包（成功直接返回 data，失败抛 ApiError）
  - 超时、重试（仅对可重投错误）、trace_id 透传

用法见同目录 example.py。
"""
import json
import time
import uuid
import urllib.request
import urllib.error
import urllib.parse


class ApiError(Exception):
    """网关返回 code != 0 时抛出。"""

    def __init__(self, code, message, trace_id="", http_status=0, data=None):
        super().__init__("[%s] %s" % (code, message))
        self.code = code
        self.message = message
        self.trace_id = trace_id
        self.http_status = http_status
        self.data = data


class GatewayClient:
    def __init__(self, base_url="http://127.0.0.1:8900", api_key=None,
                 timeout=30, retries=0):
        self.base = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.retries = retries
        self.last_trace_id = None

    # ---------- 底层请求 ----------
    def request(self, method, path, body=None, params=None, api_key=True):
        """返回信封里的 data；失败抛 ApiError。"""
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None})
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "X-Trace-Id": uuid.uuid4().hex[:16],
        }
        if api_key and self.api_key:
            headers["X-API-Key"] = self.api_key

        last_exc = None
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=raw, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                    http_status = resp.status
            except urllib.error.HTTPError as e:
                http_status = e.code
                try:
                    payload = json.loads(e.read().decode("utf-8"))
                except Exception:
                    payload = {"code": 50001, "message": e.reason}
            except urllib.error.URLError as e:
                last_exc = e
                if attempt < self.retries:
                    time.sleep(0.3 * (attempt + 1))
                    continue
                raise ApiError(50201, "网络不可达: %s" % e.reason)

            code = payload.get("code", 50001)
            self.last_trace_id = payload.get("trace_id")
            if code == 0:
                return payload.get("data")
            err = ApiError(code, payload.get("message", "error"),
                           self.last_trace_id or "", http_status, payload.get("data"))
            # 只对可重投的服务端错误重试
            if code in (50201, 50401) and attempt < self.retries:
                last_exc = err
                time.sleep(0.3 * (attempt + 1))
                continue
            raise err
        raise last_exc or ApiError(50001, "request failed")

    def get(self, path, params=None, api_key=True):
        return self.request("GET", path, params=params, api_key=api_key)

    def post(self, path, body=None, api_key=True):
        return self.request("POST", path, body=body, api_key=api_key)

    # ---------- 平台能力 ----------
    def health(self):
        return self.get("/api/v1/health", api_key=False)

    def role(self):
        return self.get("/api/v1/platform/api/role")

    def chat(self, text, session_id=None):
        return self.post("/api/v1/platform/api/chat",
                         {"text": text, "session_id": session_id})

    def sessions(self):
        return self.get("/api/v1/platform/api/sessions")

    def audit(self):
        return self.get("/api/v1/platform/api/audit")

    def kb_lookup(self, q):
        return self.get("/api/v1/platform/api/kb/lookup", {"q": q})

    def stats_summary(self, days=30):
        return self.get("/api/v1/platform/api/stats/summary", {"days": days})

    # ---------- 商品流转能力 ----------
    def push_event(self, event):
        """推送商品状态事件。event_id 幂等；失败抛 ApiError（409 业务拒绝 / 503 可重投）。"""
        return self.post("/api/v1/stock/events", event)

    def stock_stats(self, minutes=60):
        return self.get("/api/v1/stock/stats", {"minutes": minutes})

    def stock_latency(self, minutes=60):
        return self.get("/api/v1/stock/latency", {"minutes": minutes})

    def deadletter(self):
        return self.get("/api/v1/stock/deadletter")

    def stock_summary(self):
        return self.get("/api/v1/stock/stock")

    def replay(self, event_id):
        return self.post("/api/v1/stock/replay", {"event_id": event_id})


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    key = sys.argv[1] if len(sys.argv) > 1 else "dw_analyst_2026_demo"
    c = GatewayClient(api_key=key, retries=1)
    print("health:", json.dumps(c.health(), ensure_ascii=False)[:300])
    print("role:", json.dumps(c.role(), ensure_ascii=False)[:300])
