# -*- coding: utf-8 -*-
"""把 pluginlib（契约唯一实现）接到插件里。

pluginlib 位于 agent-plugins/pluginlib/，本文件位于 agent-plugins/plugins/nl2s/，
所以向上两级就是 agent-plugins 根目录，加进 sys.path 即可 import pluginlib。
**不改 pluginlib 任何一行。**
"""
import os
import sys

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
_APPS_ROOT = os.path.dirname(os.path.dirname(_PLUGIN_DIR))  # → agent-plugins
if _APPS_ROOT not in sys.path:
    sys.path.insert(0, _APPS_ROOT)

from pluginlib import (ok, fail, timed, ERRORS, validate_params,  # noqa: E402
                       load_manifest, make_cli)

try:
    from pluginlib.validate import guarded  # noqa: E402
except ImportError:  # 老版本 pluginlib 没有 guarded 时自行兜底
    def guarded(manifest, fn):
        def wrapper(params, ctx=None):
            clean, err = validate_params(manifest, params or {})
            if err:
                return fail("BAD_PARAMS", err,
                            plugin=manifest["name"], version=manifest["version"])
            try:
                r = fn(clean, ctx or {})
            except Exception as e:  # noqa: BLE001
                import traceback
                traceback.print_exc()
                return fail("INTERNAL", "%s: %s" % (type(e).__name__, e),
                            plugin=manifest["name"], version=manifest["version"])
            return r
        return wrapper

MANIFEST = load_manifest(_PLUGIN_DIR)

__all__ = ["ok", "fail", "timed", "ERRORS", "validate_params", "load_manifest",
           "make_cli", "guarded", "MANIFEST"]
