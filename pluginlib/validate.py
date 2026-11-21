# -*- coding: utf-8 -*-
"""manifest 加载 + 参数校验 + 信封兜底。"""
import json
import os
import sys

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
    """返回 (清洗后的 params, 错误信息 or None)。多给的参数直接丢掉。

    类型校验不能只看 isinstance：
      - `"false"` 字符串一路传到插件后，dml 里 `bool("false")` 是 True（方向错了）；
      - `"3"` 传给 integer 字段能过 int()，但 `"3.7"` 会抛；
      - number 没有区间校验，`delta_amount=-99999` 只能靠 dml 自己兜。
    这些都在契约层收口，插件就不用各写一遍。
    """
    spec = manifest.get("params", {})
    if not isinstance(params, dict):
        return {}, "params 必须是 JSON 对象"
    out = {}
    for name, s in spec.items():
        s = s if isinstance(s, dict) else {}
        if name in params and params[name] is not None:
            v = params[name]
            t = s.get("type", "string")
            if t == "string" and not isinstance(v, str):
                return {}, "参数 %s 应为字符串" % name
            if t == "integer":
                if isinstance(v, bool):
                    return {}, "参数 %s 应为整数（收到布尔值）" % name
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    return {}, "参数 %s 应为整数" % name
            elif t == "number":
                if isinstance(v, bool):
                    return {}, "参数 %s 应为数字（收到布尔值）" % name
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    return {}, "参数 %s 应为数字" % name
            elif t == "boolean":
                if isinstance(v, str):
                    v = v.strip().lower() in ("1", "true", "yes", "on", "y")
                else:
                    v = bool(v)
            if t in ("integer", "number"):
                if "min" in s and v < s["min"]:
                    return {}, "参数 %s 小于下限 %s" % (name, s["min"])
                if "max" in s and v > s["max"]:
                    return {}, "参数 %s 大于上限 %s" % (name, s["max"])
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
            msg = "%s: %s" % (type(e).__name__, e)
            # inproc 模式下 print_exc 会直接把堆栈打进服务日志（含绝对路径）。
            # 默认只留一行；需要排障时设 PLUGIN_DEBUG=1。
            if os.environ.get("PLUGIN_DEBUG"):
                import traceback
                traceback.print_exc()
            else:
                sys.stderr.write("[plugin:%s] %s\n" % (manifest["name"], msg))
            return fail("INTERNAL", msg,
                        plugin=manifest["name"], version=manifest["version"])
        if not isinstance(r, dict) or "ok" not in r:
            return fail("INTERNAL", "插件返回了非法信封",
                        plugin=manifest["name"], version=manifest["version"])
        return r
    return wrapper