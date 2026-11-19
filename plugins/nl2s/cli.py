# -*- coding: utf-8 -*-
"""nl2s 命令行入口（契约第 5 节）。

  python -m plugins.nl2s.cli describe
  python -m plugins.nl2s.cli run --params '{"db":"excel_import","question":"…"}'
  python -m plugins.nl2s.cli run --params-file p.json
  echo '{…}' | python -m plugins.nl2s.cli run --stdin

stdout 只输出一行合法 JSON；日志走 stderr。退出码 0/2/3。
"""
import os
import sys

if __package__ in (None, ""):
    # 允许直接脚本运行：python plugins/nl2s/cli.py
    _here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.dirname(os.path.dirname(_here)))
    __package__ = "plugins.nl2s"

from .compat import make_cli, MANIFEST  # noqa: E402
from .plugin import run  # noqa: E402


def main(argv=None):
    return make_cli(run, MANIFEST, argv)


if __name__ == "__main__":
    sys.exit(main())
