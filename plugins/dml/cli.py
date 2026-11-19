# -*- coding: utf-8 -*-
"""dml CLI。"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from pluginlib import cli  # noqa: E402
from plugins.dml import plugin  # noqa: E402


def main():
    return cli.make_cli(plugin.run, plugin.MANIFEST)


if __name__ == "__main__":
    sys.exit(main())