# -*- coding: utf-8 -*-
"""测试公共件：路径、假插件根目录、LLM stub。"""
import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ORCH_DIR = os.path.dirname(TESTS_DIR)
PROJECT_ROOT = os.path.dirname(ORCH_DIR)
FAKE_PROJECT = os.path.join(TESTS_DIR, "fake_project")
FAKES_ROOT = os.path.join(FAKE_PROJECT, "plugins")   # 契约布局：plugins/<name>/

for p in (PROJECT_ROOT, ORCH_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass


class StubLLM(object):
    """替换 router.llm 的两个入口，用来离线测决策/总结逻辑（不发请求）。"""

    def __init__(self):
        self.calls = []
        self.chat_replies = []      # 队列：每次 chat() 弹一个
        self.text_replies = []
        self.chat_raises = []       # 队列：抛 LLMError 而不是返回

    def chat(self, messages, tools=None, tool_choice=None, timeout=None,
             max_tokens=None, temperature=None):
        self.calls.append({"kind": "chat", "tools": tools, "messages": messages})
        if self.chat_raises:
            raise self.chat_raises.pop(0)
        if not self.chat_replies:
            return _chat_result({"content": ""})
        r = self.chat_replies.pop(0)
        if isinstance(r, dict) and "message" in r:      # 完整 chat 结果
            out = _chat_result(r["message"], r.get("usage"), r.get("elapsed_ms", 1))
            return out
        return _chat_result(r if isinstance(r, dict) else {"content": r})

    def text(self, messages, timeout=None, via_core=True):
        self.calls.append({"kind": "text", "messages": messages})
        if not self.text_replies:
            return {"text": "", "elapsed_ms": 1, "via": "stub", "usage": {},
                    "prompt_chars": 1}
        r = self.text_replies.pop(0)
        return {"text": r, "elapsed_ms": 1, "via": "stub", "usage": {},
                "prompt_chars": 1}

    # 供 router 内部调用的辅助
    def _prompt_chars(self, messages):
        return sum(len(str(m.get("content") or "")) for m in messages)

    def warn(self, msg):
        pass

    def config_summary(self):
        return {"base": "stub", "model": "stub", "key_set": True,
                "source": "stub", "deterministic": True, "timeout": 1}


def _chat_result(message, usage=None, elapsed_ms=1):
    return {"message": message, "usage": usage or {}, "elapsed_ms": elapsed_ms,
            "model": "stub", "id": "stub-1", "finish_reason": "stop"}


def tool_call_message(name, args, call_id="call_1"):
    import json
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": call_id, "type": "function",
                            "function": {"name": name,
                                         "arguments": json.dumps(args, ensure_ascii=False)}}]}
