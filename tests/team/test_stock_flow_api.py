# -*- coding: utf-8 -*-
"""商品流转事件服务的契约验收（真实 MySQL）。

用户故事：
  1. 对接方发来一条坏报文（缺字段/类型错），服务必须回 4xx，
     不能回 503——否则事件源会把它当临时故障无限重投；
  2. 一条因「未入仓就售出」被拒的事件，等商品入仓后重放应成功，
     并且从死信队列消失，不能反复出现在待处理列表里。
"""
import datetime
import os
import sys
import unittest
import uuid

from tests.team.helpers import http, serve

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STOCK_SRC = os.path.join(ROOT, "stock-flow", "src")
if STOCK_SRC not in sys.path:
    sys.path.insert(0, STOCK_SRC)

import db as stockdb          # noqa: E402
import monitor                # noqa: E402
import receiver               # noqa: E402
from sqlalchemy import text   # noqa: E402


def _eid(tag):
    return "TEAM-%s-%s" % (tag, uuid.uuid4().hex[:10])


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class StockFlowApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = receiver.BoundedServer(("127.0.0.1", 0), receiver.Handler)
        cls._serve = serve(cls.srv)
        cls.base = cls._serve.__enter__()
        cls.engine = receiver.ENGINE

    @classmethod
    def tearDownClass(cls):
        cls._serve.__exit__(None, None, None)

    def _post(self, path, obj):
        return http("POST", self.base + path, obj, timeout=30)

    def _produce(self, qty=5):
        eid = _eid("produce")
        body = {
            "event_id": eid, "event_type": "product_produced",
            "event_time": _now(), "source": "team-test",
            "payload": {"sku_code": "TEAM-SKU-" + uuid.uuid4().hex[:8],
                        "product_name": "团队验收商品", "category_id": 100,
                        "brand": "TEAM", "list_price": 100, "sale_price": 80,
                        "cost_price": 50, "qty": qty},
        }
        st, _, resp = self._post("/events", body)
        self.assertEqual(st, 200, resp)
        return body, resp["product_id"]

    def test_missing_required_field_is_400(self):
        body = {
            "event_id": _eid("bad-missing"), "event_type": "product_produced",
            # 故意缺 event_time
            "payload": {"sku_code": "TEAM-X", "qty": 1},
        }
        st, _, resp = self._post("/events", body)
        self.assertEqual(st, 400, resp)              # 修复前：503
        self.assertEqual(resp.get("error"), "bad_request", resp)

    def test_unknown_event_type_is_400(self):
        body = {
            "event_id": _eid("bad-type"), "event_type": "product_exploded",
            "event_time": _now(), "payload": {"qty": 1},
        }
        st, _, resp = self._post("/events", body)
        self.assertEqual(st, 400, resp)              # 修复前：503
        self.assertEqual(resp.get("error"), "bad_request", resp)

    def test_wrong_qty_type_is_400(self):
        body = {
            "event_id": _eid("bad-qty"), "event_type": "product_produced",
            "event_time": _now(), "payload": {"sku_code": "TEAM-QTY", "qty": "abc"},
        }
        st, _, resp = self._post("/events", body)
        self.assertEqual(st, 400, resp)              # 修复前：503
        self.assertEqual(resp.get("error"), "bad_request", resp)

    def test_wrong_price_type_is_400(self):
        """审计 P1 #6：list_price/sale_price/cost_price 坏数值必须 400，不能 503。"""
        for field in ("list_price", "sale_price", "cost_price"):
            payload = {"sku_code": "TEAM-PRICE-" + uuid.uuid4().hex[:8],
                       "qty": 1, field: "abc"}
            body = {"event_id": _eid("bad-price"), "event_type": "product_produced",
                    "event_time": _now(), "source": "team-test", "payload": payload}
            st, _, resp = self._post("/events", body)
            self.assertEqual(st, 400, "%s: %r" % (field, resp))   # 修复前：503
            self.assertEqual(resp.get("error"), "bad_request", resp)

    def test_replay_clears_deadletter(self):
        _, pid = self._produce(qty=5)

        # 未入仓就卖 → 业务拒绝，进死信
        sell_eid = _eid("sell")
        sell = {
            "event_id": sell_eid, "event_type": "product_sold",
            "event_time": _now(), "source": "team-test",
            "payload": {"product_id": pid, "qty": 1},
        }
        st, _, resp = self._post("/events", sell)
        self.assertEqual(st, 409, resp)
        self.assertEqual(resp.get("error"), "invalid_transition", resp)

        st, _, dl = http("GET", self.base + "/deadletter")
        self.assertEqual(st, 200, dl)
        self.assertIn(sell_eid, [x["event_id"] for x in dl.get("items") or []])

        # 入仓后重放：现在应该能成功
        recv_eid = _eid("recv")
        st, _, resp = self._post("/events", {
            "event_id": recv_eid, "event_type": "product_received",
            "event_time": _now(), "source": "team-test",
            "payload": {"product_id": pid, "qty": 1, "warehouse": "团队仓"},
        })
        self.assertEqual(st, 200, resp)

        st, _, resp = self._post("/replay", {"event_id": sell_eid})
        self.assertEqual(st, 200, resp)
        self.assertTrue(resp.get("ok"), resp)

        st, _, dl = http("GET", self.base + "/deadletter")
        self.assertEqual(st, 200, dl)
        self.assertNotIn(sell_eid, [x["event_id"] for x in dl.get("items") or []],
                         "重放成功后仍留在死信队列")   # 修复前会失败

        with self.engine.connect() as c:
            row = c.execute(text(
                "SELECT status, stock_qty FROM `excel_import`.`03_dim_product` "
                "WHERE product_id=:pid"), {"pid": pid}).fetchone()
        self.assertEqual(row[0], "on_sale")
        self.assertEqual(int(row[1]), 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
