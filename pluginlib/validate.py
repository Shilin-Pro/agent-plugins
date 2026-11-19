# -*- coding: utf-8 -*-
"""manifest 加载 + 参数校验 + 信封兜底。"""
import json
import os

from .envelope import fail

TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool}


def load_manifest(plugin_dir):
    p = os.path.join(plugin_dir, "manifest.json")
    with open(p, encoding="utf-8") as f:
        m = json.load(f)
    for k in ("name", "version", "summary", "params"):
        if k not in m:
            raise ValueError("manifest 缺少字段: " + k)
    return m


def validate_params(manifest, params):
    """返回 (清洗后的 params, 错误信息 or None)。多给的参数直接丢掉。"""
    spec = manifest.get("params", {})
    if not isinstance(params, dict):
        return {}, "params 必须是 JSON 对象"
    out = {}
    for name, s in spec.items():
        if name in params and params[name] is not None:
            v = params[name]
            t = s.get("type", "string")
            py = TYPES.get(t, str)
            if t == "string" and not isinstance(v, str):
                return {}, "参数 %s 应为字符串" % name
            if t == "integer":
                if isinstance(v, bool) or not isinstance(v, int):
                    try:
                        v = int(v)
                    except (TypeError, ValueError):
                        return {}, "参数 %s 应为整数" % name
            out[name] = v
        elif s.get("required"):
            return {}, "缺少必填参数: " + name
        elif "default" in s:
            out[name] = s["default"]
    return out, None


def guarded(manifest, fn):
    """把任何插件函数包成「绝不抛异常」的契约函数。"""
    def wrapper(params, ctx=None):
        ctx = ctx or {}
        clean, err = validate_params(manifest, params)
        if err:
            return fail("BAD_PARAMS", err, plugin=manifest["name"], version=manifest["version"])
        try:
            r = fn(clean, ctx)
        except Exception as e:  # noqa: BLE001 契约要求兜底
            import traceback
            traceback.print_exc()
            return fail("INTERNAL", "%s: %s" % (type(e).__name__, e),
                        plugin=manifest["name"], version=manifest["version"])
        if not isinstance(r, dict) or "ok" not in r:
            return fail("INTERNAL", "插件返回了非法信封",
                        plugin=manifest["name"], version=manifest["version"])
        return r
    return wrapper