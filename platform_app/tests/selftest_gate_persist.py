# -*- coding: utf-8 -*-
"""确认闸门落库：重启不丢、重复确认不重复执行、过期不可执行。

盯四件事（对应方案 §3.3 的验收标准）：
  1. 重启不丢 —— 新建 Store 指向同一个 db 文件，待确认项还在；
  2. 幂等    —— 同一个 pid 连续 claim 两次，只有第一次拿到执行权；
  3. 过期    —— TTL 到期后 claim 拒绝，且状态落成 EXPIRED；
  4. 取消    —— 取消后再 claim 拒绝，不会"显示取消、实际写成功"。

用固定小数的时间戳直接写库来模拟过期，不 sleep——测试要秒级。
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from platform_app.gate import Gate, PENDING_TTL, needs_confirm  # noqa: E402
from platform_app.store import Store  # noqa: E402

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def main():
    root = tempfile.mkdtemp(prefix="selftest_")  # 不落仓库：中断也不污染工作区
    os.makedirs(root, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="gatepersist_", dir=root)
    db = os.path.join(tmp, "p.db")
    try:
        st = Store(db)
        gate = Gate(st)

        # ---- 1. 写入与读取
        p = gate.put("s1", "dml", "把订单3001标记发货",
                     {"task": "order_ship", "params": {"order_id": 3001}},
                     preview={"would_affect": 1}, operator="u_boss")
        pid = p["id"]
        check("put 返回 pid", bool(pid) and pid.startswith("p_"), pid)
        check("put 后能 get 到", (gate.get(pid) or {}).get("plugin") == "dml")
        check("TTL 是配置值", p.get("expires_in") == PENDING_TTL, p.get("expires_in"))

        # ---- 2. 重启：换一个 Store/Gate 实例，读同一个文件
        st2 = Store(db)
        gate2 = Gate(st2)
        again = gate2.get(pid)
        check("重启后待确认项还在", again is not None and again["id"] == pid)
        check("重启后参数完整",
              ((again or {}).get("params") or {}).get("task") == "order_ship",
              (again or {}).get("params"))
        check("重启后 preview 还原成 dict",
              isinstance((again or {}).get("preview"), dict)
              and (again or {})["preview"].get("would_affect") == 1,
              (again or {}).get("preview"))

        # ---- 3. 幂等：连续 claim 两次
        t1, why1 = gate2.claim(pid, by="u_boss")
        check("第一次 claim 成功", t1 is not None and not why1, why1)
        t2, why2 = gate2.claim(pid, by="u_boss")
        check("第二次 claim 被拒绝", t2 is None, why2)
        check("拒绝原因说明正在执行", "执行中" in (why2 or ""), why2)

        # 结束之后不能再执行
        gate2.finish(pid, True, "affected=1")
        t3, why3 = gate2.claim(pid, by="u_boss")
        check("成功后不可重复执行", t3 is None, why3)
        check("成功后原因是已成功", "成功" in (why3 or ""), why3)

        # ---- 4. 取消
        pc = gate2.put("s1", "dml", "改价格", {"task": "order_price"}, operator="u_boss")
        cid = pc["id"]
        can, whyc = gate2.cancel(cid, by="u_boss")
        check("取消成功", can is not None, whyc)
        t4, why4 = gate2.claim(cid, by="u_boss")
        check("取消后不能执行", t4 is None, why4)
        check("取消后原因是已取消", "取消" in (why4 or ""), why4)

        # ---- 5. 过期
        pe = gate2.put("s1", "e2s", "导入", {"mode": "import"}, operator="u_boss")
        eid = pe["id"]
        # 直接把 expires_at 改成过去，模拟 TTL 到期
        with st2._lock, st2._conn() as c:
            c.execute("UPDATE confirm_task SET expires_at=? WHERE id=?",
                      (time.time() - 1, eid))
        check("过期项不出现在 get", gate2.get(eid) is None)
        check("过期项不出现在 list",
              all(x["id"] != eid for x in gate2.list("s1")))
        t5, why5 = gate2.claim(eid, by="u_boss")
        check("过期项不能执行", t5 is None, why5)
        check("过期原因是超时", "超时" in (why5 or ""), why5)
        with st2._lock, st2._conn() as c:
            row = c.execute("SELECT status FROM confirm_task WHERE id=?",
                            (eid,)).fetchone()
        check("过期后状态落成 EXPIRED", row and row["status"] == "EXPIRED",
              dict(row) if row else None)

        # ---- 6. 待确认列表只返回 PENDING 且未过期
        pend = gate2.list("s1")
        check("list 只返回活着的 PENDING",
              all(x["status"] == "PENDING" for x in pend) and
              all(x["id"] not in (pid, cid, eid) for x in pend),
              [x["id"] for x in pend])

        # ---- 7. 免确认规则没被改坏
        check("e2s.inspect 免确认", needs_confirm("e2s", {"mode": "inspect"}) is False)
        check("e2s.import 必须确认", needs_confirm("e2s", {"mode": "import"}) is True)
        check("e2s 缺省按 import 处理", needs_confirm("e2s", {}) is True)
        check("kb.search 免确认", needs_confirm("kb", {"mode": "search"}) is False)
        check("kb.ingest 必须确认", needs_confirm("kb", {"mode": "ingest"}) is True)
        check("nl2s 只读不需要确认", needs_confirm("nl2s", {}) is False)

        # ---- 8. 旧用法兼容：Gate() 不传 store 仍可用（单测隔离用）
        mem = Gate()
        mp = mem.put("s2", "dml", "x", {"task": "t"})
        check("内存模式 put/get 正常", (mem.get(mp["id"]) or {}).get("id") == mp["id"])
        mt, _ = mem.claim(mp["id"])
        check("内存模式 claim 正常", mt is not None)
        check("内存模式不可重复 claim", mem.claim(mp["id"])[0] is None)

        st2.close()
        st.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-40s %s" % ("OK" if ok else "FAIL", name, detail))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
