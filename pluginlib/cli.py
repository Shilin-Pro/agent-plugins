# -*- coding: utf-8 -*-
"""统一的 CLI 外壳：describe / run。stdout 只输出一行 JSON。"""
import json
import sys


def make_cli(run_func, manifest, argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        sys.stderr.write(
            "用法:\n"
            "  python -m <pkg>.cli describe\n"
            "  python -m <pkg>.cli run --params '{\"k\":\"v\"}'\n"
            "  python -m <pkg>.cli run --params-file p.json\n"
            "  echo '{}' | python -m <pkg>.cli run --stdin\n")
        return 0

    cmd = argv[0]
    if cmd == "describe":
        print(json.dumps(manifest, ensure_ascii=False))
        return 0

    if cmd != "run":
        sys.stderr.write("未知命令: %s\n" % cmd)
        return 2

    raw = None
    if "--params" in argv:
        raw = argv[argv.index("--params") + 1]
    elif "--params-file" in argv:
        with open(argv[argv.index("--params-file") + 1], encoding="utf-8") as f:
            raw = f.read()
    elif "--stdin" in argv:
        raw = sys.stdin.read()
    else:
        sys.stderr.write("需要 --params / --params-file / --stdin\n")
        return 2

    try:
        params = json.loads(raw)
    except json.JSONDecodeError as e:
        print(json.dumps({"ok": False,
                          "error": {"code": "BAD_PARAMS", "message": "JSON 解析失败: %s" % e,
                                    "hint": "检查引号转义"},
                          "meta": {"plugin": manifest["name"]}}, ensure_ascii=False))
        return 2

    result = run_func(params)
    print(json.dumps(result, ensure_ascii=False))
    if result.get("ok"):
        return 0
    # 契约：参数错误退出码 2，运行错误退出码 3
    code = (result.get("error") or {}).get("code")
    return 2 if code == "BAD_PARAMS" else 3