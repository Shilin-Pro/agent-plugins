# -*- coding: utf-8 -*-
"""e2s 命令行入口（契约第 5 节，与 nl2s 完全一致的用法）。

  python -m plugins.e2s.cli describe
  python -m plugins.e2s.cli run --params '{"path":"x.xlsx","db":"mydb"}'
  python -m plugins.e2s.cli run --params-file p.json
  echo '{...}' | python -m plugins.e2s.cli run --stdin

stdout 只输出一行合法 JSON（结果信封），其余日志走 stderr。
退出码：0 成功 / 2 参数错误 / 3 运行错误。

cwd 必须是 E:\dify实战\agent-plugins（这样 python -m plugins.e2s.cli 能找到包）。

为什么不用 pluginlib.cli.make_cli：
  契约退出码是「2 = 参数错误」，这个「参数」既包括 JSON 解析失败、缺必填，
  也包括值域/路径这类语义错误。make_cli 的判定是「成功→0，否则→3」，
  于是 BAD_PARAMS 会被报成 3。这里只把这一处收紧成「BAD_PARAMS → 2」，
  其余（stdout 单行 JSON / 日志走 stderr / describe 原样打印 manifest）完全照契约。
"""
import json
import os
import sys

if __name__ == "__main__" and __package__ in (None, ""):
    # 允许直接 python plugins/e2s/cli.py 跑：把 agent-plugins 补进 sys.path
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))))

from . import _paths                    # 先修 sys.path / 编码
from .plugin import MANIFEST, run

USAGE = """用法:
  python -m plugins.e2s.cli describe
  python -m plugins.e2s.cli run --params '{"path":"x.xlsx","db":"mydb"}'
  python -m plugins.e2s.cli run --params-file p.json
  echo '{}' | python -m plugins.e2s.cli run --stdin
"""


def _emit(obj):
    """stdout 只写一行 JSON。"""
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _bad_params(message, hint="检查参数名和 JSON 格式"):
    return {"ok": False,
            "error": {"code": "BAD_PARAMS", "message": message, "hint": hint},
            "meta": {"elapsed_ms": 0, "plugin": MANIFEST.get("name", "e2s"),
                     "version": MANIFEST.get("version", "1.0.0")}}


def exit_code_of(result):
    """契约第 5 节：0 成功 / 2 参数错误 / 3 运行错误。"""
    if result.get("ok"):
        return 0
    code = (result.get("error") or {}).get("code")
    return 2 if code == "BAD_PARAMS" else 3


def read_raw(argv):
    """--params / --params-file / --stdin 三选一，返回 (原文, 错误信息)。"""
    if "--params" in argv:
        i = argv.index("--params")
        if i + 1 >= len(argv):
            return None, "--params 后面要跟一个 JSON 字符串"
        return argv[i + 1], None
    if "--params-file" in argv:
        i = argv.index("--params-file")
        if i + 1 >= len(argv):
            return None, "--params-file 后面要跟文件路径"
        p = argv[i + 1]
        try:
            with open(p, encoding="utf-8-sig") as f:
                return f.read(), None
        except OSError as e:
            return None, "读不了参数文件 %s: %s" % (p, e)
    if "--stdin" in argv:
        return sys.stdin.read(), None
    return None, "需要 --params / --params-file / --stdin 之一"


def main(argv=None):
    _paths.fix_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)

    if not argv or argv[0] in ("-h", "--help", "help"):
        sys.stderr.write(USAGE)
        return 0

    cmd = argv[0]
    if cmd == "describe":
        _emit(MANIFEST)
        return 0

    if cmd != "run":
        sys.stderr.write("未知命令: %s\n\n%s" % (cmd, USAGE))
        return 2

    raw, err = read_raw(argv)
    if err:
        sys.stderr.write(err + "\n")
        _emit(_bad_params(err))
        return 2

    try:
        params = json.loads(raw)
    except ValueError as e:
        # Windows 的 PowerShell 会把双引号吃掉。这是最常见的失败原因，
        # hint 直接给 PowerShell 能照抄的写法。
        msg = "JSON 解析失败: %s" % e
        hint = ('检查引号转义；PowerShell 下改用 --stdin，例如 '
                + chr(39) + '{"path":"x.csv","db":"d"}' + chr(39)
                + " | python -m plugins.e2s.cli run --stdin")
        sys.stderr.write(msg + "\n")
        _emit(_bad_params(msg, hint))
        return 2

    result = run(params)
    _emit(result)
    return exit_code_of(result)


if __name__ == "__main__":
    sys.exit(main())
