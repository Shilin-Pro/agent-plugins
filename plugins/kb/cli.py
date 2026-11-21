# -*- coding: utf-8 -*-
"""kb 命令行入口（契约第 5 节，与 nl2s/e2s 完全一致的用法）。

  python -m plugins.kb.cli describe
  python -m plugins.kb.cli run --params '{"mode":"search","question":"…"}'
  echo '{…}' | python -m plugins.kb.cli run --stdin

stdout 只输出一行合法 JSON；日志走 stderr。退出码 0/3。

为什么必须有这个文件：orchestrator 的子进程分发默认调
`python -m plugins.<name>.cli run --stdin`——kb 没有它，所有子进程调用
都会报「插件 kb 还没有 cli.py」（实测踩过：直调 plugin.run 能用，
子进程链路全挂，两个入口必须都通）。
"""
import os
import sys

if __package__ in (None, ""):
    # 允许直接脚本运行：python plugins/kb/cli.py
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.dirname(os.path.dirname(_here)))
    __package__ = "plugins.kb"

from . import _paths  # noqa: E402  必须先切 stdout UTF-8
_paths.fix_stdio()

from pluginlib import make_cli  # noqa: E402
from .plugin import run, MANIFEST  # noqa: E402


def main(argv=None):
    return make_cli(run, MANIFEST, argv)


if __name__ == "__main__":
    sys.exit(main())
