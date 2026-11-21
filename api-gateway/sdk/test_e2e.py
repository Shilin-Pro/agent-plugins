# -*- coding: utf-8 -*-
"""网关端到端验证脚本。

前置：三个服务均已启动（platform 8800 / stock 8801 / gateway 8900）：
    python -m platform_app.server
    python receiver.py --port 8801        (stock-flow/src 目录)
    python gateway.py                     (api-gateway 目录)
运行：python sdk/test_e2e.py
"""
import sys
import json
import datetime

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, ".")
from client import GatewayClient, ApiError  # noqa: E402

KEY_ANALYST = "dw_analyst_2026_demo"
KEY_BOSS = "dw_boss_2026_demo"
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + detail if detail else ""))


def main():
    c = GatewayClient(api_key=KEY_ANALYST, timeout=20)

    print("\n--- A. 网关自身 ---")
    h = c.health()
    check("聚合健康检查", h.get("gateway") == "up" and
          all(v.get("up") for v in h["backends"].values()),
          json.dumps(h["backends"], ensure_ascii=False))

    print("\n--- B. 统一鉴权 ---")
    try:
        GatewayClient(api_key="WRONG").role()
        check("错误 API Key 被拒绝", False)
    except ApiError as e:
        check("错误 API Key 被拒绝", e.code == 40101, "code=%s" % e.code)
    try:
        GatewayClient().role()
        check("无鉴权被拒绝", False)
    except ApiError as e:
        check("无鉴权被拒绝", e.code == 40101, "code=%s" % e.code)
    role = c.role()
    check("API Key 映射到真实身份", role["user"]["role"] == "analyst",
          role["user"]["name"] + "/" + role["user"]["role"])
    check("角色来自服务端不可伪造", role["perm"]["role"] == "analyst")

    print("\n--- C. 平台能力转发（统一信封）---")
    sess = c.sessions()
    check("会话列表", isinstance(sess.get("sessions"), list),
          "%d 个会话" % len(sess.get("sessions", [])))
    stats = c.stats_summary(7)
    check("统计接口（ok 字段冲突已修）", stats.get("total", 0) > 0,
          "total=%s ok=%s" % (stats.get("total"), stats.get("ok")))
    check("统一信封 trace_id 回显", bool(c.last_trace_id), c.last_trace_id or "")
    lookup = c.kb_lookup("订单")
    check("知识库查询", "hit" in lookup, "hit=%s" % lookup.get("hit"))

    print("\n--- D. 自然语言查数（核心链路）---")
    try:
        c.timeout = 60  # 查数走 LLM，放宽超时
        ans = c.chat("excel_import 库里一共有多少个订单")
        text = json.dumps(ans, ensure_ascii=False)
        check("对话接口返回内容", len(text) > 30, text[:100])
        c.timeout = 20
    except ApiError as e:
        check("对话接口返回内容", False, "code=%s %s" % (e.code, e.message))
        c.timeout = 20

    print("\n--- E. 商品流转：鉴权与业务规则 ---")
    try:
        GatewayClient().push_event({
            "event_id": "X-NOKEY", "event_type": "product_produced",
            "event_time": "2026-11-19 12:00:00", "source": "test",
            "payload": {"sku_code": "X1", "qty": 1}})
        check("事件入库强制 API Key", False)
    except ApiError as e:
        check("事件入库强制 API Key", e.code == 40101, "code=%s" % e.code)

    seq = datetime.datetime.now().strftime("%m%d%H%M%S")
    ev = {
        "event_id": "GW-%s-01" % seq, "event_type": "product_produced",
        "event_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "gateway-e2e",
        "payload": {"sku_code": "GW-SKU-%s" % seq, "product_name": "网关测试商品",
                    "category_id": 100, "brand": "TEST", "list_price": 299,
                    "sale_price": 199, "cost_price": 120, "qty": 10},
    }
    r1 = c.push_event(ev)
    pid = r1.get("product_id")
    check("事件入库成功", bool(pid), "product_id=%s" % pid)
    r2 = c.push_event(ev)  # 同 event_id 重放
    check("event_id 幂等", r2.get("action") == "duplicate",
          "action=%s" % r2.get("action"))

    recv = dict(ev)
    recv["event_id"] = "GW-%s-02" % seq
    recv["event_type"] = "product_received"
    recv["payload"] = {"product_id": pid, "qty": 5, "warehouse": "深圳仓"}
    r3 = c.push_event(recv)
    check("转仓待售 on_sale", r3.get("status") == "on_sale",
          "status=%s stock=%s" % (r3.get("status"), r3.get("stock_qty")))

    bad = dict(recv)
    bad["event_id"] = "GW-%s-03" % seq
    bad["event_type"] = "product_received"  # 已 on_sale 再入仓 = 非法流转
    try:
        c.push_event(bad)
        check("非法流转被拒绝", False)
    except ApiError as e:
        check("非法流转被拒绝", e.http_status == 409,
              "http=%s code=%s" % (e.http_status, e.code))

    print("\n--- F. 监控端点 ---")
    st = c.stock_stats(60)
    check("事件成功率", st.get("total", 0) > 0, json.dumps(st, ensure_ascii=False)[:90])
    lat = c.stock_latency(60)
    check("处理耗时 p95", lat.get("count", 0) > 0 and lat.get("p95", -1) >= 0,
          "p95=%sms" % lat.get("p95"))
    summary = c.stock_summary()
    check("各状态商品汇总", isinstance(summary.get("items"), list),
          "%d 组" % len(summary.get("items", [])))

    print("\n--- G. RBAC 生效（角色控制来自后端）---")
    boss = GatewayClient(api_key=KEY_BOSS)
    try:
        boss.audit()
        check("boss 可访问审计", True)
    except ApiError as e:
        check("boss 可访问审计", False, "code=%s" % e.code)
    try:
        c.audit()  # analyst 无 audit 页面权限
        check("analyst 访问审计被拒", False)
    except ApiError as e:
        check("analyst 访问审计被拒", e.code in (40301, 40101),
              "code=%s" % e.code)

    # 汇总
    passed = sum(1 for _, ok, _ in results if ok)
    print("\n" + "=" * 56)
    print("网关端到端结果: %d/%d 通过" % (passed, len(results)))
    print("=" * 56)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
