# -*- coding: utf-8 -*-
"""监控查询：入库延迟、成功率、死信、积压。
监控只负责「发现」，不保证送达——保证靠 ACK + 幂等 + 事务（见 engine.py）。
"""
from sqlalchemy import text
from db import DB_NAME
from engine import EVENT_LOG, STATUS_LOG, PRODUCT


def _q(s):
    return s


def stats(engine, minutes=60):
    """近 N 分钟的入库健康度。延迟 = 事件时间 → 入库台账时间。"""
    with engine.connect() as c:
        row = c.execute(text(
            "SELECT COUNT(*) total,"
            " SUM(result='success') ok,"
            " SUM(result='duplicate') dup,"
            " SUM(result='rejected') rejected,"
            " SUM(result='error') err"
            " FROM %s WHERE received_at >= DATE_SUB(NOW(), INTERVAL :m MINUTE)" % EVENT_LOG),
            dict(m=minutes)).fetchone()
    total, ok, dup, rej, err = [int(x or 0) for x in row[:5]]
    return {
        "window_minutes": minutes,
        "total": total, "success": ok, "duplicate": dup,
        "rejected": rej, "error": err,
        "success_rate": round(ok * 100.0 / total, 1) if total else 100.0,
    }


def latency(engine, minutes=60):
    """处理耗时分布（毫秒）。用应用侧 process_ms，避开应用与 DB 的时钟差。"""
    with engine.connect() as c:
        rows = list(c.execute(text(
            "SELECT process_ms FROM %s WHERE result='success' "
            "AND process_ms IS NOT NULL "
            "AND received_at >= DATE_SUB(NOW(), INTERVAL :m MINUTE) "
            "ORDER BY process_ms" % EVENT_LOG), dict(m=minutes)))
    ds = sorted(int(r[0]) for r in rows if r[0] is not None)
    if not ds:
        return {"count": 0, "unit": "ms", "p50": 0, "p95": 0, "max": 0}
    def pct(q):
        return ds[min(len(ds) - 1, int(len(ds) * q))]
    return {"count": len(ds), "unit": "ms",
            "p50": pct(0.5), "p95": pct(0.95), "max": ds[-1]}


def deadletter(engine, limit=20):
    """失败/被拒事件，供人工排查和重放。"""
    with engine.connect() as c:
        rows = list(c.execute(text(
            "SELECT event_id,event_type,result,error,payload,received_at "
            "FROM %s WHERE result IN ('rejected','error') "
            "ORDER BY id DESC LIMIT :n" % EVENT_LOG), dict(n=limit)))
    return [dict(event_id=r[0], event_type=r[1], result=r[2], error=r[3],
                 payload=r[4], received_at=str(r[5])) for r in rows]


def status_summary(engine):
    with engine.connect() as c:
        rows = list(c.execute(text(
            "SELECT status,COUNT(*) n,SUM(stock_qty) stock FROM %s GROUP BY status" % PRODUCT)))
    return [dict(status=r[0], products=int(r[1]), stock=int(r[2] or 0)) for r in rows]


def mark_replayed(engine, event_id):
    """重放成功后把原失败记录改成 success，让它从死信队列消失。

    台账有 event_id 唯一键，成功重放时 _record_event 的 INSERT IGNORE 不会
    覆盖旧行；不显式更新，死信会永远留着，运营会以为重放没生效（BUG-007）。
    """
    with engine.begin() as c:
        cur = c.execute(text(
            "UPDATE %s SET result='success', error='' "
            "WHERE event_id=:eid AND result IN ('rejected','error')" % EVENT_LOG),
            dict(eid=event_id))
    return cur.rowcount or 0


def failed_event_payload(engine, event_id):
    """取回失败事件的原始 payload，用于 /replay 重放。"""
    with engine.connect() as c:
        row = c.execute(text(
            "SELECT event_type,source,payload FROM %s "
            "WHERE event_id=:eid AND result IN ('rejected','error') "
            "ORDER BY id DESC LIMIT 1" % EVENT_LOG), dict(eid=event_id)).fetchone()
    if not row:
        return None
    import json
    return dict(event_type=row[0], source=row[1], payload=json.loads(row[2] or "{}"))
