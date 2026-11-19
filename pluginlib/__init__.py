# -*- coding: utf-8 -*-
"""pluginlib —— 契约的唯一实现。只放协议，不放业务。"""

try:
    from .envelope import ok, fail, timed, ERRORS
    from .validate import validate_params, load_manifest
    from .cli import make_cli
except ImportError:  # 允许直接以脚本方式运行
    from envelope import ok, fail, timed, ERRORS
    from validate import validate_params, load_manifest
    from cli import make_cli

__all__ = ["ok", "fail", "timed", "ERRORS", "validate_params",
           "load_manifest", "make_cli"]
__version__ = "1.0.0"