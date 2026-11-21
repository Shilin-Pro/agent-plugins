# -*- coding: utf-8 -*-
"""状态机引擎：事件 → 校验 → 乐观锁写库 → 日志。

并发安全三件套：
  1. event_id 唯一索引 → 幂等，重复投递不写重
  2. WHERE status = :expect → 乐观锁，两个通道同时改不会覆盖
  3. 事务内 UPDATE + INSERT 日志 → 要么都成，要么都回滚
"""
import datetime
import re

from sqlalchemy import text

from db import DB_NAME

VALID_TYPES = {"product_produced", "product_received", "product_sold"}
PRODUCING, ON_SALE, SOLD = "producing", "on_sale", "sold"
LEGACY_STATES = {"off_shelf", "out_of_stock"}


class EventError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _q(name):
    """表名加库名，防注入：表名来自代码常量，不取用户输入。"""
    return "`%s`.`%s`" % (DB_NAME, name)


PRODUCT = _q("03_dim_product")
STATUS_LOG = _q("product_status_log")
EVENT_LOG = _q("product_event_log")


def validate_envelope(ev):
    """严格校验事件信封，任何字段不合法直接 bad_request。"""
    if not isinstance(ev, dict):
        raise EventError("bad_request", "事件必须是 JSON 对象")
    for k in ("event_id", "event_type", "event_time", "payload"):
        if not ev.get(k):
            raise EventError("bad_request", "缺少字段: %s" % k)
    if not isinstance(ev["event_id"], str) or len(ev["event_id"]) > 120:
        raise EventError("bad_request", "event_id 必须是 <=120 字符的字符串")
    if not re.match(r"^[A-Za-z0-9_.:-]+$", ev["event_id"]):
        raise EventError("bad_request", "event_id 只能含字母数字和 _ . : -")
    if ev["event_type"] not in VALID_TYPES:
        raise EventError("bad_request", "未知 event_type: %s" % ev["event_type"])
    if not isinstance(ev["payload"], dict):
        raise EventError("bad_request", "payload 必须是对象")
    try:
        datetime.datetime.strptime(str(ev["event_time"])[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise EventError("bad_request", "event_time 格式须为 YYYY-MM-DD HH:MM:SS")
    return ev


def _record_event(conn, ev, result, error="", product_id=None, process_ms=None):
    """事件台账：成功/失败都记，便于排障和重放。失败不抛异常干扰主流程。"""
    try:
        import json
        conn.execute(text(
            "INSERT IGNORE INTO %s (event_id,event_type,source,payload,result,error,product_id,process_ms) "
            "VALUES (:eid,:etype,:src,:payload,:result,:error,:pid,:pms)" % EVENT_LOG),
            dict(eid=ev["event_id"], etype=ev["event_type"],
                 src=str(ev.get("source") or "")[:60],
                 payload=json.dumps(ev["payload"], ensure_ascii=False)[:2000],
                 result=result, error=str(error)[:120], pid=product_id,
                 pms=process_ms))
    except Exception:
        pass  # 台账写失败不影响业务


def _log_status(conn, ev, product_id, sku, from_status, to_status,
                qty_delta, order_no=None, warehouse=None):
    conn.execute(text(
        "INSERT INTO %s (product_id,sku_code,from_status,to_status,qty_delta,"
        "event_id,event_type,source,order_no,warehouse,changed_at) "
        "VALUES (:pid,:sku,:frm,:to,:delta,:eid,:etype,:src,:order_no,:warehouse,:changed)" % STATUS_LOG),
        dict(pid=product_id, sku=sku, frm=from_status, to=to_status,
             delta=qty_delta, eid=ev["event_id"], etype=ev["event_type"],
             src=str(ev.get("source") or "")[:60], order_no=order_no,
             warehouse=warehouse, changed=ev["event_time"][:19]))


def apply_event(engine, ev):
    """执行一个事件，返回结果 dict。所有异常转成结构化错误。"""
    import time
    t_start = time.perf_counter()
    try:
        validate_envelope(ev)
    except EventError as e:
        # 坏报文是客户端问题（4xx），receiver 不能回 503 —— 否则事件源
        # 会把它当临时故障无限重投（BUG-006）。
        eid = ev.get("event_id") if isinstance(ev, dict) else None
        return dict(ok=False, event_id=eid, error=e.code, message=e.msg)
    etype = ev["event_type"]
    p = ev["payload"]
    eid = ev["event_id"]

    try:
        with engine.begin() as conn:
            # ---- 幂等前置检查：日志里已有就当成功，不重复执行 ----
            exists = conn.execute(text(
                "SELECT product_id FROM %s WHERE event_id=:eid" % STATUS_LOG),
                dict(eid=eid)).fetchone()
            if exists:
                _record_event(conn, ev, "duplicate", product_id=exists[0],
                              process_ms=int((time.perf_counter() - t_start) * 1000))
                return dict(ok=True, event_id=eid, action="duplicate",
                            product_id=exists[0], message="event already applied")

            if etype == "product_produced":
                result = _produce(conn, ev, p)
            elif etype == "product_received":
                result = _receive(conn, ev, p)
            else:
                result = _sell(conn, ev, p)

            _record_event(conn, ev, "success", product_id=result["product_id"],
                          process_ms=int((time.perf_counter() - t_start) * 1000))
            result["ok"] = True
            result["event_id"] = eid
            return result

    except EventError as e:
        # 业务拒绝也要落台账（事务已回滚，这里用新事务）
        with engine.begin() as conn:
            _record_event(conn, ev, "rejected", e.msg,
                          process_ms=int((time.perf_counter() - t_start) * 1000))
        return dict(ok=False, event_id=eid, error=e.code, message=e.msg)
    except Exception as e:
        with engine.begin() as conn:
            _record_event(conn, ev, "error", str(e),
                          process_ms=int((time.perf_counter() - t_start) * 1000))
        return dict(ok=False, event_id=eid, error="internal_error", message=str(e)[:200])


def _produce(conn, ev, p):
    """流水线产出：新建商品，status=producing。按 sku_code 幂等。"""
    sku = str(p.get("sku_code") or "").strip()
    if not sku:
        raise EventError("bad_request", "product_produced 需要 sku_code")
    qty = _int_field(p, "qty")
    if qty <= 0:
        raise EventError("bad_request", "qty 必须为正整数")
    # 审计 P1 #6：价格是数值字段，坏 payload 是客户端问题 -> bad_request(400)，
    # 不能落到通用 except 变成 internal_error(503)（否则事件源会无限重投）。
    list_price = _num_field(p, "list_price")
    sale_price = _num_field(p, "sale_price")
    cost_price = _num_field(p, "cost_price")

    row = conn.execute(text(
        "SELECT product_id FROM %s WHERE sku_code=:sku LIMIT 1" % PRODUCT),
        dict(sku=sku)).fetchone()
    if row:
        raise EventError("duplicate", "SKU 已存在: %s (product_id=%s)" % (sku, row[0]))

    # 分配 product_id：03_dim_product 主键非自增，用独立序列表 + 行锁取号
    seq = _q("product_id_seq")
    conn.execute(text("SELECT next_val FROM %s WHERE id=1 FOR UPDATE" % seq))
    conn.execute(text("UPDATE %s SET next_val=next_val+1 WHERE id=1" % seq))
    pid = conn.execute(text("SELECT next_val-1 FROM %s WHERE id=1" % seq)).scalar()

    conn.execute(text(
        "INSERT INTO %s (product_id,sku_code,product_name,category_id,brand,list_price,"
        "sale_price,cost_price,stock_qty,status,created_at) "
        "VALUES (:pid,:sku,:name,:cat,:brand,:lp,:sp,:cp,:qty,:status,:created)" % PRODUCT),
        dict(pid=pid, sku=sku, name=str(p.get("product_name") or sku)[:128],
             cat=_int_field(p, "category_id"), brand=str(p.get("brand") or "")[:64],
             lp=list_price, sp=sale_price, cp=cost_price, qty=qty,
             status=PRODUCING, created=ev["event_time"][:19]))
    _log_status(conn, ev, pid, sku, None, PRODUCING, qty)
    return dict(action="produced", product_id=pid, message="created",
                status=PRODUCING, stock_qty=qty)


def _receive(conn, ev, p):
    """转仓库：producing → on_sale。乐观锁锁定当前状态。"""
    pid = _pid(p)
    qty = _int_field(p, "qty")
    if qty <= 0:
        raise EventError("bad_request", "qty 必须为正整数")

    row = conn.execute(text(
        "SELECT product_id,sku_code,status,stock_qty FROM %s "
        "WHERE product_id=:pid LIMIT 1" % PRODUCT), dict(pid=pid)).fetchone()
    if not row:
        raise EventError("not_found", "商品不存在: %s" % pid)

    sku, cur_status = row[1], row[2]
    if cur_status in LEGACY_STATES:
        raise EventError("invalid_transition",
                         "商品处于遗留状态 %s，不参与状态机" % cur_status)
    if cur_status != PRODUCING:
        raise EventError("invalid_transition",
                         "当前状态 %s，只有 producing 可以转待售" % cur_status)

    # 乐观锁 UPDATE：只认 producing，并发时后到者 affected=0
    cur = conn.execute(text(
        "UPDATE %s SET status=:to, stock_qty=stock_qty+:d "
        "WHERE product_id=:pid AND status=:expect" % PRODUCT),
        dict(to=ON_SALE, d=qty, pid=pid, expect=PRODUCING))
    if cur.rowcount != 1:
        raise EventError("invalid_transition", "乐观锁拦截：状态已被并发修改")

    _log_status(conn, ev, pid, sku, PRODUCING, ON_SALE, qty,
                warehouse=p.get("warehouse"))
    return dict(action="received", product_id=pid, message="moved to on_sale",
                status=ON_SALE, stock_qty=row[3] + qty)


def _sell(conn, ev, p):
    """售出：on_sale → sold（库存归零时）。双重乐观锁：状态 + 库存。"""
    pid = _pid(p)
    qty = _int_field(p, "qty", default=1)
    if qty <= 0:
        raise EventError("bad_request", "qty 必须为正整数")

    row = conn.execute(text(
        "SELECT product_id,sku_code,status,stock_qty FROM %s "
        "WHERE product_id=:pid LIMIT 1" % PRODUCT), dict(pid=pid)).fetchone()
    if not row:
        raise EventError("not_found", "商品不存在: %s" % pid)

    sku, cur_status, stock = row[1], row[2], int(row[3])
    if cur_status in LEGACY_STATES:
        raise EventError("invalid_transition",
                         "商品处于遗留状态 %s，不参与状态机" % cur_status)
    if cur_status != ON_SALE:
        raise EventError("invalid_transition",
                         "当前状态 %s，只有 on_sale 可以售出" % cur_status)
    if stock < qty:
        raise EventError("insufficient_stock",
                         "库存不足：需要 %d，现有 %d" % (qty, stock))

    new_status = SOLD if stock == qty else ON_SALE
    # 双重乐观锁：状态 + 库存下限，并发购买时后到者 affected=0
    cur = conn.execute(text(
        "UPDATE %s SET stock_qty=stock_qty-:d, status=:to "
        "WHERE product_id=:pid AND status=:expect AND stock_qty>=:minqty" % PRODUCT),
        dict(d=qty, to=new_status, pid=pid, expect=ON_SALE, minqty=qty))
    if cur.rowcount != 1:
        raise EventError("invalid_transition", "乐观锁拦截：库存已被并发修改")

    _log_status(conn, ev, pid, sku, ON_SALE, new_status, -qty,
                order_no=str(p.get("order_no") or "")[:64])
    return dict(action="sold", product_id=pid,
                message="sold out" if new_status == SOLD else "stock reduced",
                status=new_status, stock_qty=stock - qty)


def _pid(p):
    try:
        return int(p.get("product_id"))
    except (TypeError, ValueError):
        raise EventError("bad_request", "product_id 必须是整数")


def _int_field(p, name, default=0):
    """payload 整数字段校验：错类型是 400，不是 500/503。"""
    v = p.get(name)
    if v is None or v == "":
        v = default
    try:
        return int(v)
    except (TypeError, ValueError):
        raise EventError("bad_request", "%s 必须是整数" % name)


def _num_field(p, name, default=0.0):
    """payload 数值字段校验：坏类型是 400，不是 500/503（审计 P1 #6）。

    以前价格字段直接 float(...)，'abc' 会冒到 apply_event 的通用 except，
    被 receiver 映射成 503，「payload 写错」被当成临时故障无限重投。
    """
    v = p.get(name)
    if v is None or v == "":
        return float(default)
    if isinstance(v, bool):
        raise EventError("bad_request", "%s 必须是数字" % name)
    try:
        return float(v)
    except (TypeError, ValueError):
        raise EventError("bad_request", "%s 必须是数字" % name)
