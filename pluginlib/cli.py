# -*- coding: utf-8 -*-
"""统一的 CLI 外壳：describe / run。stdout 只输出一行 JSON。

契约第 5 节要求：
  - stdout 只输出一行合法 JSON（结果信封），其余日志走 stderr；
  - 退出码：0 成功 / 2 参数错误 / 3 运行错误。

健壮性（2026-11-21 契约审查 P0-03）：以前 `--params` 缺值、`--params-file`
缺值/文件不存在/不可读都会抛未捕获异常，结果是 traceback + exit 1 + stdout
没有信封——按契约直调 CLI 的调用方（脚本/网关/新 harness）拿到的是 Python
栈而不是 BAD_PARAMS。现在参数读取整体包 try/except，统一产出合规信封。
"""
import json
import sys

USAGE = (
    "用法:\n"
    "  python -m <pkg>.cli describe\n"
    "  python -m <pkg>.cli run --params '{\"k\":\"v\"}'\n"
    "  python -m <pkg>.cli run --params-file p.json\n"
    "  echo '{}' | python -m <pkg>.cli run --stdin\n")


def _emit(obj):
    """stdout 只写一行 JSON（契约第 5 节）。"""
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _bad_params(manifest, message, hint):
    """合法失败信封：meta 三元组齐全（契约第 4 节）。"""
    return {"ok": False,
            "error": {"code": "BAD_PARAMS", "message": str(message),
                      "hint": hint},
            "meta": {"elapsed_ms": 0,
                     "plugin": manifest.get("name", ""),
                     "version": manifest.get("version", "1.0.0")}}


def _read_raw(argv):
    """--params / --params-file / --stdin 三选一，返回 (原文, 错误信息)。

    任何读取异常都转成 (None, 可读的错误信息)，绝不外抛。
    """
    try:
        if "--params" in argv:
            i = argv.index("--params")
            if i + 1 >= len(argv):
                return None, "--params 后面要跟一个 JSON 字符串"
            return argv[i + 1], None
        if "--params-file" in argv:
            i = argv.index("--params-file")
            if i + 1 >= len(argv):
                return None, "--params-file 后面要跟一个文件路径"
            path = argv[i + 1]
            try:
                with open(path, encoding="utf-8-sig") as f:
                    return f.read(), None
            except OSError as e:
                return None, "读不了参数文件 %s: %s" % (path, e)
        if "--stdin" in argv:
            return sys.stdin.read(), None
        return None, "需要 --params / --params-file / --stdin 之一"
    except Exception as e:  # noqa: BLE001  参数读取绝不外抛
        return None, "读取参数失败: %s: %s" % (type(e).__name__, e)


def make_cli(run_func, manifest, argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        sys.stderr.write(USAGE)
        return 0

    cmd = argv[0]
    if cmd == "describe":
        _emit(manifest)
        return 0

    if cmd != "run":
        # 未知命令也是"参数错误"：给合规信封而不是只有 stderr
        _emit(_bad_params(manifest, "未知命令: %s" % cmd,
                          "只支持 describe / run"))
        return 2

    raw, err = _read_raw(argv)
    if err:
        sys.stderr.write(err + "\n")
        _emit(_bad_params(manifest, err, "检查参数名和写法"))
        return 2

    try:
        params = json.loads(raw)
    except ValueError as e:
        msg = "JSON 解析失败: %s" % e
        sys.stderr.write(msg + "\n")
        _emit(_bad_params(manifest, msg,
                          '检查引号转义；PowerShell 下改用 --stdin'))
        return 2

    if not isinstance(params, dict):
        msg = "params 必须是 JSON 对象（收到 %s）" % type(params).__name__
        sys.stderr.write(msg + "\n")
        _emit(_bad_params(manifest, msg, "传 {...} 形式的 JSON 对象"))
        return 2

    result = run_func(params)
    _emit(result)
    if result.get("ok"):
        return 0
    # 契约：参数错误退出码 2，运行错误退出码 3
    code = (result.get("error") or {}).get("code")
    if code == "BAD_PARAMS":
        return 2
    return 3
