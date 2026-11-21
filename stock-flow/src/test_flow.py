# -*- coding: utf-8 -*-
"""端到端自测：直接调引擎，验证状态机 + 幂等 + 乐观锁 + 监控查询。
不启 HTTP 服务，不污染存量商品（只新建测试 SKU）。
"""
import datetime
import sys

from db import get_engine
from engine import apply_event
import monitor

E = get_engine()
T0 = datetime.datetime.now().strftime("%m%d%H%M%S")


def ev(etype, eid_suffix, payload, source="selftest"):
    return {
        "event_id": "TEST-%s-%s" % (T0, eid_suffix),
        "event_type": etype,
        "event_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
        "payload": payload,
    }


def run(name, cond, detail=""):
    flag = "PASS" if cond else "FAIL"
    print("[%s] %-30s %s" % (flag, name, detail))
    return cond


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    results = []

    # 1. 生产
    e1 = ev("product_produced", "01", {
        "sku_code": "SELFTEST-%s" % T0, "product_name": "自测商品",
        "category_id": 100, "brand": "Test", "list_price": 100,
        "sale_price": 80, "cost_price": 50, "qty": 5})
    r1 = apply_event(E, e1)
    pid = r1.get("product_id")
    results.append(run("生产入库 producing", r1.get("ok") and r1.get("status") == "producing",
                       "pid=%s" % pid))

    # 2. 幂等：同 event_id 重投
    r2 = apply_event(E, e1)
    results.append(run("幂等重投不重复", r2.get("ok") and r2.get("action") == "duplicate"))

    # 3. 非法：未入仓直接卖
    r3 = apply_event(E, ev("product_sold", "03", {"product_id": pid, "qty": 1}))
    results.append(run("未入仓不能售卖", not r3.get("ok") and r3.get("error") == "invalid_transition",
                       r3.get("message", "")))

    # 4. 入仓 producing → on_sale
    r4 = apply_event(E, ev("product_received", "04", {
        "product_id": pid, "qty": 1, "warehouse": "深圳仓"}))
    stock_after_receive = r4.get("stock_qty")
    results.append(run("转仓库 on_sale", r4.get("ok") and r4.get("status") == "on_sale",
                       "stock=%s" % stock_after_receive))

    # 5. 非法：重复入仓
    r5 = apply_event(E, ev("product_received", "05", {"product_id": pid, "qty": 5}))
    results.append(run("重复入仓被拒", not r5.get("ok") and r5.get("error") == "invalid_transition"))

    # 6. 库存不足
    r6 = apply_event(E, ev("product_sold", "06", {"product_id": pid, "qty": 99}))
    results.append(run("库存不足被拒", not r6.get("ok") and r6.get("error") == "insufficient_stock"))

    # 7. 售卖（库存归零 → sold）
    r7 = apply_event(E, ev("product_sold", "07", {
        "product_id": pid, "qty": stock_after_receive, "order_no": "SO-TEST-0001"}))
    results.append(run("售罄转 sold", r7.get("ok") and r7.get("status") == "sold"
                       and r7.get("stock_qty") == 0,
                       "sold=%s qty=%s" % (r7.get("status"), r7.get("stock_qty"))))

    # 8. 遗留状态拦截（找 off_shelf / out_of_stock 商品）
    from sqlalchemy import text
    with E.connect() as c:
        legacy = c.execute(text(
            "SELECT product_id FROM `excel_import`.`03_dim_product` "
            "WHERE status IN ('off_shelf','out_of_stock') LIMIT 1")).fetchone()
    if legacy:
        r8 = apply_event(E, ev("product_sold", "08", {"product_id": legacy[0], "qty": 1}))
        results.append(run("遗留状态被拦截", not r8.get("ok") and r8.get("error") == "invalid_transition",
                           "pid=%s" % legacy[0]))
    else:
        results.append(run("遗留状态被拦截（无样本，跳过）", True))

    # 9. 监控查询
    st = monitor.stats(E, 5)
    lat = monitor.latency(E, 5)
    dl = monitor.deadletter(E, 50)
    results.append(run("监控 stats", st["total"] > 0,
                       "total=%s rate=%s%%" % (st["total"], st["success_rate"])))
    results.append(run("监控 latency", lat["count"] > 0 and lat["p95"] >= 0,
                       "p95=%sms" % lat["p95"]))
    results.append(run("监控 deadletter", any(x["event_id"].startswith("TEST-") for x in dl),
                       "dead=%s" % len(dl)))

    print("\n%d/%d passed" % (sum(results), len(results)))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
