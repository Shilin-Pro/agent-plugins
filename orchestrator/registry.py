# -*- coding: utf-8 -*-
"""插件注册表：扫 plugins/*/manifest.json，返回 {name: manifest}。

只读。不 import 插件代码（插件可能正在被别的 agent 写、可能语法错误/崩溃），
所以这里对每个目录都是纯文件读取 + JSON 解析，坏 manifest 只记录不抛。
"""
import json
import os

try:
    from . import paths
except ImportError:  # 允许直接跑
    import paths  # type: ignore


REQUIRED = ("name", "version", "summary", "params")

# 契约第 2 节的硬上限（超出只警告，不拒绝 —— 别人的 manifest 不能因为我们崩）
LIMITS = {"summary": 60, "when_to_use": 40, "when_not_to_use": 40}


def _read_json(p):
    with open(p, encoding="utf-8-sig") as f:
        return json.load(f)


class PluginRecord(object):
    """一个插件目录的扫描结果。"""

    __slots__ = ("dir_name", "dir", "manifest", "manifest_path", "error", "warnings")

    def __init__(self, dir_name, dir_path):
        self.dir_name = dir_name
        self.dir = dir_path
        self.manifest_path = os.path.join(dir_path, "manifest.json")
        self.manifest = None
        self.error = None
        self.warnings = []

    @property
    def ok(self):
        return self.manifest is not None and self.error is None

    @property
    def name(self):
        if self.manifest and self.manifest.get("name"):
            return self.manifest["name"]
        return self.dir_name

    def to_dict(self):
        return {"name": self.name, "dir": self.dir, "ok": self.ok,
                "error": self.error, "warnings": self.warnings,
                "summary": (self.manifest or {}).get("summary", "")}


def _validate(name, manifest):
    """返回 (错误 or None, 警告列表)。"""
    warnings = []
    if not isinstance(manifest, dict):
        return "manifest 不是 JSON 对象", warnings
    missing = [k for k in REQUIRED if k not in manifest]
    if missing:
        return "manifest 缺少字段: " + ", ".join(missing), warnings

    mname = manifest.get("name")
    if mname != name:
        warnings.append("manifest.name(%r) 与目录名(%r) 不一致，以 manifest 为准" % (mname, name))

    if not isinstance(manifest.get("params"), dict):
        return "manifest.params 必须是对象", warnings
    for pname, spec in manifest["params"].items():
        if not isinstance(spec, dict):
            warnings.append("参数 %s 的定义不是对象" % pname)
            continue
        if "desc" not in spec:
            warnings.append("参数 %s 缺 desc" % pname)
        if "required" not in spec:
            warnings.append("参数 %s 缺 required" % pname)

    for field, limit in LIMITS.items():
        v = manifest.get(field)
        if isinstance(v, str) and len(v) > limit:
            warnings.append("%s 长度 %d 超契约上限 %d 字" % (field, len(v), limit))
    return None, warnings


def discover(plugins_root=None):
    """扫描插件目录。

    返回 dict: {name: PluginRecord}（按目录名排序，保证可复现）。
    """
    root = plugins_root or paths.PLUGINS_ROOT
    out = {}
    if not os.path.isdir(root):
        return out
    for dir_name in sorted(os.listdir(root)):
        if dir_name.startswith("_") or dir_name.startswith("."):
            continue
        dir_path = os.path.join(root, dir_name)
        if not os.path.isdir(dir_path):
            continue
        rec = PluginRecord(dir_name, dir_path)
        if not os.path.exists(rec.manifest_path):
            rec.error = "目录下没有 manifest.json"
            out["!" + dir_name] = rec   # 用 ! 前缀放进结果，避免和历史名字冲突
            continue
        try:
            manifest = _read_json(rec.manifest_path)
        except json.JSONDecodeError as e:
            rec.error = "manifest.json 不是合法 JSON: %s" % e
            out["!" + dir_name] = rec
            continue
        except OSError as e:
            rec.error = "读 manifest.json 失败: %s" % e
            out["!" + dir_name] = rec
            continue

        err, warnings = _validate(dir_name, manifest)
        rec.warnings = warnings
        if err:
            rec.error = err
            out["!" + dir_name] = rec
            continue
        rec.manifest = manifest
        name = manifest["name"]
        if name in out:
            rec.error = "插件名重复: " + name
            out["!" + dir_name] = rec
            continue
        out[name] = rec
    return out


def manifests(plugins_root=None, only_ok=True):
    """{name: manifest} —— 契约要求的主接口。"""
    recs = discover(plugins_root)
    return {k: v.manifest for k, v in recs.items()
            if (v.ok or not only_ok)}


def load(plugins_root=None):
    """返回 (manifests, problems)。

    problems: [{name, dir, error, warnings}]，供 CLI 打印诊断。
    """
    recs = discover(plugins_root)
    good, bad = {}, []
    for key, rec in recs.items():
        if rec.ok:
            good[rec.name] = rec.manifest
        else:
            bad.append(rec.to_dict())
    return good, bad


def get(name, plugins_root=None):
    return manifests(plugins_root).get(name)


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    ms, bad = load()
    print(json.dumps({"plugins": sorted(ms), "problems": bad},
                     ensure_ascii=False, indent=2))
    for n, m in ms.items():
        print("%-8s v%s  %s" % (n, m.get("version"), m.get("summary")))
