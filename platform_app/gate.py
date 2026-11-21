# -*- coding: utf-8 -*-
"""安全网关：写操作必须人工确认后才能执行。

设计背景：
nl2s 是只读的（guard 挡掉所有写），dml 是固化写操作。
但即使 SQL 固化，**让 LLM 自主决定「什么时候写库」仍然不安全**。
所以平台层加了一道人工闸门：

    用户说「把订单3001标记发货」
      → 主 LLM 决策 → dml 插件
      → 平台拦截：不执行，先返回「待确认」
      → 前端展示「将执行 order_ship，参数 {...}，影响 1 行」
      → 人工点「确认」 → 才真正执行

e2s 也必须过闸门（审计 P0 #1）
------------------------------
e2s 的 import 模式会 `DROP TABLE IF EXISTS` 再重建，破坏力比 dml 的 UPDATE 大。
它不是"只导入"的无害操作，所以：
  - mode=inspect  只探测结构、不写库 -> 免确认
  - mode=import   建表灌数（含 drop） -> 必须确认

落库（2026-11-21）
-----------------
早期版本把待确认项放在进程内 dict 里，服务一重启就丢：
用户看着确认卡片，重启后点「确认」只得到"不存在或已过期"，数据库一次都没写。
现在默认落 `confirm_task` 表，状态机：

    PENDING -> EXECUTING -> SUCCEEDED / FAILED
    PENDING -> CANCELLED
    PENDING -> EXPIRED（TTL 到期）

`claim()` 是唯一的执行入口：它用
`UPDATE ... WHERE id=? AND status='PENDING' AND expires_at>?`
做原子抢占，rowcount==1 才允许执行。这样"两个人同时点确认"只会执行一次，
不需要额外的分布式锁。

`Gate()` 不带参数时仍然退化为进程内队列——只给单元测试隔离用，
服务端必须传 Store（见 server.py 的 `GATE = Gate(STORE)`）。
"""
import time
import uuid

# 需要人工确认的插件
WRITE_PLUGINS = {"dml", "e2s", "kb"}

# 有些插件只在特定模式下才危险（免确认的白名单）
CONFIRM_EXEMPT_MODES = {
    "e2s": ("inspect",),
    "kb": ("search", "status"),     # 导入文档会写知识库 → 必须确认（审计 P0 #1 同理）
}

# 待确认请求的存活时间（秒）
PENDING_TTL = 600

# 过期扫描的最小间隔：每次 get/list 都 UPDATE 一遍太浪费
_GC_INTERVAL_S = 30


def needs_confirm(plugin, params=None):
    """这个插件 + 这组参数，是否需要人工确认。

    参数级判断是必须的：e2s 的 inspect 只是"看看能不能导"，
    连它也要确认的话，用户每次探测结构都要点一次，闸门会被当成噪音。
    """
    if plugin not in WRITE_PLUGINS:
        return False
    exempt = CONFIRM_EXEMPT_MODES.get(plugin) or ()
    if not exempt:
        return True
    mode = str((params or {}).get("mode") or "import").strip().lower()
    return mode not in exempt


class Gate(object):
    """待确认写操作队列。

    store 为空时退化为进程内 dict（仅供单测构造）；
    传 Store 则落库，重启不丢。
    """

    def __init__(self, store=None):
        self._store = store
        self._pending = {}          # 仅 store 为空时使用
        self._last_gc = 0.0

    # ---------------------------------------------------------------- 判定
    def needs_confirm(self, plugin, params=None):
        return needs_confirm(plugin, params)

    # ---------------------------------------------------------------- 写入
    def put(self, sid, plugin, question, params, preview=None, operator=None):
        """登记一个待确认写操作。

        pid 用 uuid4：以前是「毫秒 + 队列长度」，同一毫秒内 pop 后长度回退
        会覆盖旧项，极端情况下会执行错参数（审计 P2 #20）。
        """
        now = time.time()
        row = {
            "id": "p_" + uuid.uuid4().hex,
            "session_id": sid,
            "plugin": plugin,
            "question": question,
            "params": params,
            "preview": preview,
            "operator": operator,
            "status": "PENDING",
            "created_at": now,
            "expires_at": now + PENDING_TTL,
        }
        if self._store is not None:
            self._store.put_confirm(row)
        else:
            self._pending[row["id"]] = row
        self._gc()
        row["expires_in"] = PENDING_TTL
        return row

    # ---------------------------------------------------------------- 读取
    def get(self, pid):
        self._gc()
        if self._store is not None:
            p = self._store.get_confirm(pid)
            if not p:
                return None
            # 过期的不再返回：调用方按"不存在或已过期"处理即可。
            # 状态由 _gc() 统一落成 EXPIRED，这里不改库，避免读操作写库。
            if p.get("status") == "PENDING" and (p.get("expires_at") or 0) <= time.time():
                return None
            return p
        p = self._pending.get(pid)
        if p and p["created_at"] + PENDING_TTL <= time.time():
            self._pending.pop(pid, None)
            return None
        return p

    def claim(self, pid, by=None):
        """抢占执行权：PENDING -> EXECUTING。

        返回 (task, "") 表示抢到；返回 (None, 原因) 表示不能执行。
        这是执行写操作的唯一入口——不要再用 get() 判断完就去执行。
        """
        if self._store is not None:
            task, why = self._store.claim_confirm(pid, by=by)
            return task, _reason_text(why)
        p = self._pending.get(pid)
        if not p:
            return None, "待确认请求不存在或已过期"
        if p.get("status") != "PENDING":
            # 内存模式也要守同一条规则，否则自测环境与落库环境行为不一致，
            # "重复确认只执行一次"会在真实部署里才暴露。
            return None, _reason_text("ALREADY_" + str(p.get("status")))
        if p["created_at"] + PENDING_TTL <= time.time():
            self._pending.pop(pid, None)
            return None, "这条确认已超时（%d 秒内未处理），请重新发起" % PENDING_TTL
        p["status"] = "EXECUTING"
        return p, ""

    def cancel(self, pid, by=None):
        """取消：PENDING -> CANCELLED。"""
        if self._store is not None:
            task, why = self._store.cancel_confirm(pid, by=by)
            return task, _reason_text(why)
        p = self._pending.pop(pid, None)
        if not p:
            return None, "待确认请求不存在或已过期"
        p["status"] = "CANCELLED"
        return p, ""

    def finish(self, pid, ok, detail=""):
        """执行结束：EXECUTING -> SUCCEEDED / FAILED。"""
        if self._store is not None:
            self._store.finish_confirm(pid, ok, detail)
            return
        p = self._pending.get(pid)
        if p:
            p["status"] = "SUCCEEDED" if ok else "FAILED"

    def list(self, sid=None):
        self._gc()
        if self._store is not None:
            return self._store.list_confirm(sid=sid)
        now = time.time()
        items = [v for v in self._pending.values()
                 if v["created_at"] + PENDING_TTL > now and v.get("status") == "PENDING"]
        if sid:
            items = [x for x in items if x["session_id"] == sid]
        return sorted(items, key=lambda x: x["created_at"])

    # ---------------------------------------------------------------- 清理
    def _gc(self):
        """把过期的 PENDING 落成 EXPIRED。

        节流：get/list 是高频调用，没必要每次都写库。
        """
        now = time.time()
        if now - self._last_gc < _GC_INTERVAL_S:
            return
        self._last_gc = now
        if self._store is not None:
            try:
                self._store.expire_confirm(now)
            except Exception:  # noqa: BLE001  清理失败不能影响主流程
                pass
            return
        for k in [k for k, v in self._pending.items()
                  if now - v["created_at"] > PENDING_TTL]:
            self._pending.pop(k, None)


def _reason_text(why):
    """把 store 的状态码翻成用户能看懂的话。

    以前统一返回"不存在或已过期"，审计里分不清到底是哪一种，
    用户也没法判断该重新发起还是找别人确认。
    """
    if not why:
        return ""
    if why == "EXPIRED":
        return "这条确认已超时（%d 秒内未处理），请重新发起" % PENDING_TTL
    if why == "NOT_FOUND":
        return "待确认请求不存在（可能链接已失效）"
    if why.startswith("ALREADY_"):
        st = why[len("ALREADY_"):]
        return {
            "EXECUTING": "这条操作正在执行中，请勿重复提交",
            "SUCCEEDED": "这条操作已经执行成功过了，不会重复执行",
            "FAILED": "这条操作上次执行失败了，请重新发起",
            "CANCELLED": "这条操作已被取消",
            "EXPIRED": "这条确认已超时，请重新发起",
        }.get(st, "这条操作当前状态是 %s，无法再处理" % st)
    return why
