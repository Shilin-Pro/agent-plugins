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
    """进程内待确认队列。单机够用，多实例需换 Redis。"""

    def __init__(self):
        self._pending = {}

    def needs_confirm(self, plugin, params=None):
        return needs_confirm(plugin, params)

    def put(self, sid, plugin, question, params, preview=None, operator=None):
        """登记一个待确认写操作。

        pid 用 uuid4：以前是「毫秒 + 队列长度」，同一毫秒内 pop 后长度回退
        会覆盖旧项，极端情况下会执行错参数（审计 P2 #20）。
        """
        pid = "p_" + uuid.uuid4().hex
        self._pending[pid] = {
            "id": pid,
            "session_id": sid,
            "plugin": plugin,
            "question": question,
            "params": params,
            "preview": preview,
            "operator": operator,
            "created_at": time.time(),
        }
        self._gc()
        return self._pending[pid]

    def get(self, pid):
        self._gc()
        return self._pending.get(pid)

    def pop(self, pid):
        self._gc()
        return self._pending.pop(pid, None)

    def list(self, sid=None):
        self._gc()
        items = list(self._pending.values())
        if sid:
            items = [x for x in items if x["session_id"] == sid]
        return sorted(items, key=lambda x: x["created_at"])

    def _gc(self):
        now = time.time()
        for k in [k for k, v in self._pending.items() if now - v["created_at"] > PENDING_TTL]:
            self._pending.pop(k, None)
