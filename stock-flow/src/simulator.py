# -*- coding: utf-8 -*-
"""模拟事件发生器：没有真实事件源时，用它产生标准信封事件跑通全链路。

Also 用来压测监控：--count 50 --interval 0.2 会产生延迟分布。
"""
import argparse
import datetime
import json
import random
import sys
import time
import urllib.request

BRANDS = ["DemoTech", "Nova", "Orbit", "Vertex"]
CATS = [100, 200, 300]
WH = ["深圳仓", "上海仓", "北京仓"]


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def post(url, ev, timeout=5):
    data = json.dumps(ev, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))
    except Exception as e:
        return 0, {"ok": False, "error": "network", "message": str(e)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8801/events")
    ap.add_argument("--count", type=int, default=12)
    ap.add_argument("--interval", type=float, default=0.8)
    ap.add_argument("--prefix", default="SIM")
    args = ap.parse_args()

    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    seed = datetime.datetime.now().strftime("%m%d%H%M%S")
    # 跟踪每个商品的状态和库存，只发合法事件（真实事件源天然有序，这里模拟这种有序性）
    inventory = {}         # pid -> {"status": str, "stock": int}
    seq = 0

    for i in range(args.count):
        seq += 1
        eid = "%s-%s-%06d" % (args.prefix, seed, seq)
        # 优先让待入仓商品入仓、在售商品售出，否则才生产新品（保证事件序列合法）
        waiting_receive = [p for p, v in inventory.items() if v["status"] == "producing"]
        on_sale_ids = [p for p, v in inventory.items() if v["status"] == "on_sale" and v["stock"] > 0]
        if waiting_receive and random.random() < 0.5:
            etype_choice = "receive"
        elif on_sale_ids and random.random() < 0.45:
            etype_choice = "sell"
        else:
            etype_choice = "produce"

        if etype_choice == "produce":
            price = round(random.uniform(199, 3999), 2)
            ev = {
                "event_id": eid, "event_type": "product_produced",
                "event_time": now(), "source": "line-%d" % random.randint(1, 3),
                "payload": {
                    "sku_code": "SKU-%s-%04d" % (seed, seq),
                    "product_name": "模拟商品 %s-%d" % (seed, seq),
                    "category_id": random.choice(CATS),
                    "brand": random.choice(BRANDS),
                    "list_price": price,
                    "sale_price": round(price * 0.85, 2),
                    "cost_price": round(price * 0.6, 2),
                    "qty": random.randint(10, 100),
                }}
        elif etype_choice == "receive":
            pid = random.choice(waiting_receive)
            add = random.randint(0, 10)
            ev = {
                "event_id": eid, "event_type": "product_received",
                "event_time": now(), "source": "wms",
                "payload": {"product_id": pid, "qty": add if add > 0 else 1,
                            "warehouse": random.choice(WH)},
            }
        else:
            pid = random.choice(on_sale_ids)
            sell_qty = random.randint(1, min(3, inventory[pid]["stock"]))
            ev = {
                "event_id": eid, "event_type": "product_sold",
                "event_time": now(), "source": "pos",
                "payload": {"product_id": pid, "qty": sell_qty,
                            "order_no": "SO-%s-%04d" % (seed, seq)},
            }

        code, res = post(args.url, ev)
        ok = res.get("ok")
        print("[%02d/%02d] %-18s %-17s HTTP %s  %s" % (
            i + 1, args.count, ev["event_type"], eid[-12:], code,
            "OK" if ok else "%s: %s" % (res.get("error"), str(res.get("message"))[:36])))
        if ok:
            et = ev["event_type"]
            if et == "product_produced":
                inventory[res["product_id"]] = {
                    "status": "producing",
                    "stock": ev["payload"]["qty"]}
            elif et == "product_received":
                inventory[pid]["status"] = "on_sale"
                inventory[pid]["stock"] += ev["payload"]["qty"]
            elif et == "product_sold":
                inventory[pid]["stock"] -= ev["payload"]["qty"]
                if inventory[pid]["stock"] <= 0:
                    inventory[pid]["status"] = "sold"
        time.sleep(args.interval)

    print("\ndone. tracked products:", len(inventory))


if __name__ == "__main__":
    main()
