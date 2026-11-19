# -*- coding: utf-8 -*-
"""假插件 CLI：只实现契约（stdout 一行 JSON / 退出码 0|2|3），不依赖 pluginlib。

存在的意义：orchestrator 只认契约，不认插件实现。这些假插件从零实现一遍契约，
正好反过来验证 orchestrator 没有偷偷依赖插件内部结构。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = os.path.basename(HERE)


def load_manifest():
    with open(os.path.join(HERE, "manifest.json"), encoding="utf-8") as f:
        return json.load(f)


def env_ok(data, ms=1):
    return {"ok": True, "data": data,
            "meta": {"elapsed_ms": ms, "plugin": NAME, "version": "0.1.0"}}


def env_fail(code, message, hint):
    return {"ok": False, "error": {"code": code, "message": message, "hint": hint},
            "meta": {"elapsed_ms": 1, "plugin": NAME, "version": "0.1.0"}}


def main(argv):
    if not argv:
        sys.stderr.write("usage: cli describe | cli run --stdin\n")
        return 2
    if argv[0] == "describe":
        print(json.dumps(load_manifest(), ensure_ascii=False))
        return 0
    if argv[0] != "run":
        sys.stderr.write("unknown command\n")
        return 2
    raw = ""
    if "--stdin" in argv:
        raw = sys.stdin.read()
    elif "--params" in argv:
        raw = argv[argv.index("--params") + 1]
    try:
        params = json.loads(raw or "{}")
    except json.JSONDecodeError as e:
        print(json.dumps({"ok": False,
                          "error": {"code": "BAD_PARAMS", "message": str(e), "hint": "检查 JSON"},
                          "meta": {"plugin": NAME}}, ensure_ascii=False))
        return 2

    db = params.get("db") or ""
    if not db:
        result = env_fail("BAD_PARAMS", "缺少 db 参数", "补上 db 参数后重试")
        print(json.dumps(result, ensure_ascii=False))
        return 2
    limit = int(params.get("max_rows") or 100)
    rows = [{"dim": "alpha", "cnt": 12}, {"dim": "beta", "cnt": 7},
            {"dim": "gamma", "cnt": 3}][:limit]
    result = env_ok({"rows": rows, "db": db,
                     "question": params.get("question", ""),
                     "note": "fakesql 伪造数据，不连数据库"})
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
