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
"""
import time

# 需要人工确认的插件
WRITE_PLUGINS = {"dml"}

# 待确认请求的存活时间（秒）
PENDING_TTL = 600


class Gate(object):
    """进程内待确认队列。单机够用，多实例需换 Redis。"""

    def __init__(self):
        self._pending = {}

    def needs_confirm(self, plugin):
        return plugin in WRITE_PLUGINS

    def put(self, sid, plugin, question, params, preview=None):
        """登记一个待确认写操作。"""
        pid = "p_" + str(int(time.time() * 1000)) + "_" + str(len(self._pending))
        self._pending[pid] = {
            "id": pid,
            "session_id": sid,
            "plugin": plugin,
            "question": question,
            "params": params,
            "preview": preview,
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