# -*- coding: utf-8 -*-
"""假插件：故意往 stdout 打日志（违反契约），验证 dispatch 的容错解析。"""
import json
import sys

if __name__ == "__main__":
    sys.stdin.read()
    print("INFO 我是日志，不该出现在 stdout")
    print(json.dumps({"ok": True, "data": {"rows": [{"a": 1}]},
                      "meta": {"elapsed_ms": 1, "plugin": "fakeloggy",
                               "version": "0.1.0"}}, ensure_ascii=False))
