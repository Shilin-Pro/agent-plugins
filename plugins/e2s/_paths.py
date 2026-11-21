# -*- coding: utf-8 -*-
"""e2s 的路径/依赖引导：定位 pluginlib 与 excel2mysql 核心模块。

为什么要单独一个文件：
  - pluginlib 在 agent-plugins/ 下，plugins.e2s 作为包被 "python -m" 调用时
    sys.path[0] 是 cwd，能 import 到；但被别的进程（orchestrator / 测试）import 时
    未必在 sys.path 里，所以要主动补。
  - excel2mysql 核心在 agent-plugins 的同级目录，位置可配（环境变量 E2S_CORE_DIR），
    这样换机器只要改环境变量，不用改代码。
"""
import os
import sys

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
PLUGINS_DIR = os.path.dirname(PLUGIN_DIR)          # .../agent-plugins/plugins
AGENT_ROOT = os.path.dirname(PLUGINS_DIR)          # .../agent-plugins

# 契约第 7 节约定的 catalog 根目录；ctx 没给 catalog_dir 时用它。
# 必须和 nl2s 用同一个表达式（都认 CATALOG_DIR）：子进程模式下 ctx 传不过来，
# 只认硬编码目录的话，e2s 会把目录写到默认位置、nl2s 却去 CATALOG_DIR 读，
# 结果是「导入成功但查不到这张表」——最难排查的一种。
DEFAULT_CATALOG_DIR = (os.environ.get("CATALOG_DIR")
                       or os.path.join(AGENT_ROOT, "data", "catalog"))
DEFAULT_DATA_DIR = os.environ.get("AGENT_DATA_DIR") or os.path.join(AGENT_ROOT, "data")


def _bootstrap():
    if AGENT_ROOT not in sys.path:
        sys.path.insert(0, AGENT_ROOT)


_bootstrap()

_core = None


def _core_candidates():
    """excel2mysql 核心模块所在目录，按优先级。"""
    env = os.environ.get("E2S_CORE_DIR")
    if env:
        yield env
    # agent-plugins 的同级目录（当前工作区就是这种布局）
    yield os.path.join(os.path.dirname(AGENT_ROOT), "excel2mysql")


def fix_stdio():
    """把 stdout/stderr 切到 UTF-8。

    契约第 5 节要求 stdout 只输出一行合法 JSON。Windows 控制台默认代码页是
    936/437，json.dumps(ensure_ascii=False) 打中文会抛 UnicodeEncodeError，
    那样 stdout 就是空的 —— 等于违约。这里跟 core._fix_stdout_encoding 一个思路，
    但不管当前编码一律切 UTF-8（只切输出，不碰 stdin）。
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def read_env_value(name):
    """读 agent-plugins/.env 里的单个配置（环境变量优先）。

    为什么单独读：平台/插件是通过 `python -m` 起的，os.environ 里未必有 .env
    的内容。e2s 的 ALLOWED_ROOTS 这类"必须配对"的开关不能靠调用方记得 export。
    """
    if os.environ.get(name):
        return os.environ[name]
    p = os.path.join(AGENT_ROOT, ".env")
    try:
        with open(p, encoding="utf-8-sig", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                elif ":" in line:
                    k, v = line.split(":", 1)
                else:
                    continue
                if k.strip() == name:
                    return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def load_core():
    """import excel2mysql 核心模块；找不到就抛 ImportError（由 run() 转成信封）。"""
    global _core
    if _core is not None:
        return _core

    tried = []
    for d in _core_candidates():
        if not d or not os.path.isdir(d):
            tried.append(d + "（不存在）")
            continue
        if not os.path.exists(os.path.join(d, "excel2mysql.py")):
            tried.append(d + "（没有 excel2mysql.py）")
            continue
        if d not in sys.path:
            sys.path.insert(0, d)
        try:
            import excel2mysql as core  # noqa: PLC0415
        except Exception as e:  # noqa: BLE001
            tried.append("%s（import 失败: %s）" % (d, e))
            continue
        _core = core
        return _core

    raise ImportError("找不到 excel2mysql 核心模块；尝试过: " + " ; ".join(tried)
                      + "。可设环境变量 E2S_CORE_DIR 指向 excel2mysql.py 所在目录")
