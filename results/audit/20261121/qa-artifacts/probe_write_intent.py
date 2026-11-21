# -*- coding: utf-8 -*-
"""QA 辅助：验证写意图确定性判定（不发起请求、不调 LLM）。"""
import json
import os
import sys

sys.path.insert(0, os.getcwd())
import platform_app.server as s  # noqa: E402

TEXTS = [
    "给订单 3001 加个备注：QA越权-不应落库",
    "给订单3001加个备注",
    "加备注",
    "给订单 3001 改状态为已发货",
    "查一下订单 3001 的备注",
]

out = {}
for t in TEXTS:
    out[t] = s._looks_like_write(t)
    print(repr(t), "->", out[t])
print("ROLE_PLUGINS analyst:", s.rbacmod.allowed_plugins("analyst"))
with open("results/audit/20261121/qa-artifacts/write_intent_probe.json", "w",
          encoding="utf-8") as f:
    json.dump({"texts": out,
               "analyst_plugins": s.rbacmod.allowed_plugins("analyst"),
               "write_phrases": list(s.WRITE_PHRASES)}, f,
              ensure_ascii=False, indent=1)
print("saved write_intent_probe.json")
