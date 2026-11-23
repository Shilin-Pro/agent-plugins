# -*- coding: utf-8 -*-
"""分发：用子进程调用插件 CLI，插件崩溃/挂死都不影响主进程。

命令（契约第 5 节）::

    python -m plugins.<dir>.cli run --stdin      # params 走 stdin 一行 JSON
    python -m plugins.<dir>.cli describe         # 打印 manifest

为什么用子进程而不是 import：
  - 插件崩溃（段错误/OOM/死循环）只死子进程，主进程拿得到 SYNTHETIC 错误信封；
  - 插件依赖自己的 sys.path / 环境，不污染 orchestrator；
  - 天然就是契约里 CLI 那一条路，测的和跑的是同一条代码路径。
代价：每次多 ~0.1~0.3s 解释器启动，已单独记进时序表（proc_ms）。

进程内模式（inproc=True）的边界
--------------------------------
省掉解释器启动，但 Python 没法安全杀线程，所以：
  - 调用放到**独立线程**里跑，`join(timeout)` 超时就返回 TIMEOUT 信封，
    HTTP 线程立刻释放（审计 P0 #3：以前只把 timeout 透传给插件，
    插件卡住 = HTTP 线程永久占用）；
  - 并发数用信号量卡死（默认 8）。跑飞的线程会一直占着配额，
    宁可后续请求快速拿到 BUSY，也不让线程无限膨胀。
"""
import json
import os
import subprocess
import sys
import threading
import time

try:
    from . import paths
except ImportError:  # 允许直接跑
    import paths  # type: ignore


DEFAULT_TIMEOUT = 120

# 进程内并发的上限。跑飞的插件线程不会释放配额，这是刻意的：
# 让"卡住"表现为快速 BUSY，而不是把整机线程堆满。
try:
    INPROC_MAX = max(1, int(os.environ.get("ORCH_INPROC_WORKERS") or 8))
except (TypeError, ValueError):
    INPROC_MAX = 8
_INPROC_SEM = threading.BoundedSemaphore(INPROC_MAX)

# 卡死线程的配额上限（2026-11-23 修复）。
# 以前超时只返回 TIMEOUT，线程仍活着并永久占着上面那个信号量：
# 连续 8 次慢插件就把进程内模式永久打成 BUSY。现在超时会把槽位让出来，
# 但把该线程记为 zombie；zombie 数达到上限后拒绝新请求（快速 BUSY），
# 总线程数仍被 INPROC_MAX + ZOMBIE_MAX 限制住。
try:
    _INPROC_ZOMBIE_MAX = max(
        0, int(os.environ.get("ORCH_INPROC_ZOMBIE_MAX") or INPROC_MAX))
except (TypeError, ValueError):
    _INPROC_ZOMBIE_MAX = INPROC_MAX
_INPROC_ZOMBIES = 0
_INPROC_STATE_LOCK = threading.Lock()


def inproc_stats():
    """进程内分发状态，给健康检查/测试用。"""
    with _INPROC_STATE_LOCK:
        return {"workers": INPROC_MAX, "zombies": _INPROC_ZOMBIES,
                "zombie_max": _INPROC_ZOMBIE_MAX}


def python_exe():
    """子进程用哪个解释器：默认沿用当前解释器（venv），可用 ORCH_PYTHON 覆盖。"""
    return os.environ.get("ORCH_PYTHON") or sys.executable or "python"


def _child_env(pkg_root=None):
    """子进程环境：UTF-8 输出 + 包根进 PYTHONPATH。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    parts = []
    for r in (pkg_root or paths.PROJECT_ROOT, paths.PROJECT_ROOT):
        if r and r not in parts:
            parts.append(r)
    old = env.get("PYTHONPATH")
    if old:
        parts.append(old)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _synthetic(code, message, hint, plugin, elapsed_ms, **meta):
    m = {"elapsed_ms": elapsed_ms, "plugin": plugin, "version": "?",
         "synthetic": True}
    m.update(meta)
    return {"ok": False,
            "error": {"code": code, "message": message, "hint": hint},
            "meta": m}


def _parse_envelope(stdout):
    """stdout 只允许一行 JSON，但容忍插件顺手打了日志：从后往前找第一个合法 JSON。"""
    lines = [ln for ln in (stdout or "").splitlines() if ln.strip()]
    for ln in reversed(lines):
        s = ln.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "ok" in obj:
            return obj
    return None


def _tail(s, n=600):
    s = (s or "").strip()
    return s[-n:]


def package_root(record, plugins_root=None):
    """插件用 python -m plugins.<dir>.cli 调用，所以包根必须是 plugins 的父目录。

    默认为 agent-plugins/；测试里换成临时目录时按 record 的路径推。
    """
    if plugins_root:
        root = os.path.abspath(plugins_root)
    else:
        d = getattr(record, "dir", "") or ""
        root = os.path.dirname(os.path.abspath(d)) if d else paths.PLUGINS_ROOT
        root = os.path.abspath(root)
    if os.path.basename(root) == "plugins":
        return os.path.dirname(root)      # 传的是 plugins/ 本身
    d = getattr(record, "dir", "") or ""
    return os.path.dirname(os.path.abspath(d)) if d else os.path.dirname(root)


def _cwd_for(pkg_root):
    """子进程 cwd：优先包含 pluginlib 的包根（保证插件能 import pluginlib）。"""
    return pkg_root


def _run_inproc(record, params, timeout_s, dry_run=False, plugins_root=None):
    """进程内直接调 plugin.run，省掉子进程启动与重复 import。

    和子进程模式对齐三件事：
      1. 超时：调用放独立线程，`join(timeout_s)` 后仍存活就返回 TIMEOUT；
      2. 隔离：插件异常只变成 INTERNAL 信封，不外抛；
      3. 背压：并发上限 ORCH_INPROC_WORKERS（默认 8），超了立刻 BUSY。
    仍做不到的：强制杀死已经卡住的线程（Python 没有安全的线程中止），
    所以插件里必须自己看 `ctx["deadline"]` 做检查点。
    """
    global _INPROC_ZOMBIES
    import importlib
    name = getattr(record, "name", None) or getattr(record, "dir_name", "?")
    dir_name = getattr(record, "dir_name", name)
    pkg_root = package_root(record, plugins_root)
    if pkg_root not in sys.path:
        sys.path.insert(0, pkg_root)
    info = {"name": name, "dir_name": dir_name, "cmd": "inproc:plugins.%s" % dir_name,
            "cwd": pkg_root, "pkg_root": pkg_root, "timeout_s": timeout_s,
            "exit_code": 0, "elapsed_ms": 0, "proc_ms": 0,
            "stderr_tail": "", "source": "inproc"}

    if dry_run:
        info["source"] = "dry_run"
        return {"ok": True, "data": {"dry_run": True, "cmd": info["cmd"]},
                "meta": {"elapsed_ms": 0, "plugin": name, "version": "?"}}, info

    t0 = time.time()
    try:
        plugin_py = os.path.join(record.dir, "plugin.py")
        if not os.path.exists(plugin_py):
            return _synthetic("INTERNAL", "插件 %s 没有 plugin.py，无法进程内调用" % name,
                              "切成子进程模式（inproc=False），或补 plugin.py",
                              name, 0), info
        mod = importlib.import_module("plugins.%s.plugin" % dir_name)
        fn = getattr(mod, "run", None)
        if not callable(fn):
            return _synthetic("INTERNAL", "插件 %s 没有可调用的 run()" % name,
                              "检查 plugin.py 是否导出 run", name, 0), info
    except Exception as e:  # noqa: BLE001  分发层永不把异常抛给上层
        ms = int((time.time() - t0) * 1000)
        info.update(elapsed_ms=ms, source="inproc_error")
        return _synthetic("INTERNAL", "%s: %s" % (type(e).__name__, e),
                          "看 stderr 定位插件内部异常；必要时切回子进程模式",
                          name, ms), info

    budget = max(1, int(timeout_s or DEFAULT_TIMEOUT))
    if not _INPROC_SEM.acquire(blocking=False):
        info.update(source="busy")
        return _synthetic(
            "BUSY", "进程内插件并发已满（上限 %d），请稍后重试" % INPROC_MAX,
            "调大 ORCH_INPROC_WORKERS，或把平台切回子进程模式（PLATFORM_INPROC=0）",
            name, int((time.time() - t0) * 1000)), info

    # 卡死线程上限：让"超时"表现为有限数量的残留线程，而不是永久占满槽位。
    with _INPROC_STATE_LOCK:
        zombies_now = _INPROC_ZOMBIES
        if _INPROC_ZOMBIE_MAX > 0 and zombies_now >= _INPROC_ZOMBIE_MAX:
            _INPROC_SEM.release()
            info.update(source="busy", inproc_zombies=zombies_now)
            return _synthetic(
                "BUSY",
                "进程内卡死线程已达上限（%d），拒绝继续创建线程" % _INPROC_ZOMBIE_MAX,
                "调大 ORCH_INPROC_ZOMBIE_MAX，或把平台切回子进程模式"
                "（PLATFORM_INPROC=0）", name,
                int((time.time() - t0) * 1000), zombies=zombies_now), info

    ctx = {"data_dir": paths.DATA_DIR, "catalog_dir": paths.CATALOG_DIR,
           "timeout_s": budget, "dry_run": dry_run,
           # 插件自报 deadline：插件内部做长循环时必须检查它
           "deadline": time.time() + budget,
           "trace": lambda msg: sys.stderr.write("[%s] %s\n" % (name, msg))}
    holder = {}
    # 谁先（超时分支或 worker finally）拿到锁，谁负责归还槽位；
    # 超时分支额外记一个 zombie，worker 结束时负责减掉。
    lease = {"slot_released": False}

    def _worker():
        try:
            holder["env"] = fn(params or {}, ctx)
        except SystemExit as e:            # base 里的 die() 会 sys.exit
            holder["err"] = "插件触发 SystemExit(%s)" % e
        except BaseException as e:         # noqa: BLE001  含 KeyboardInterrupt 之外的一切
            holder["err"] = "%s: %s" % (type(e).__name__, e)
        finally:
            global _INPROC_ZOMBIES
            with _INPROC_STATE_LOCK:
                if lease["slot_released"]:
                    _INPROC_ZOMBIES = max(0, _INPROC_ZOMBIES - 1)
                else:
                    lease["slot_released"] = True
                    _INPROC_SEM.release()

    th = threading.Thread(target=_worker, name="inproc-%s" % name, daemon=True)
    th.start()
    th.join(budget)

    ms = int((time.time() - t0) * 1000)
    if th.is_alive():
        # 不再让卡死线程永久占槽：归还信号量，但把它计入 zombie 上限。
        # Python 无法安全杀线程，所以这是"有界泄漏"，不是真正中断。
        with _INPROC_STATE_LOCK:
            if not lease["slot_released"]:
                lease["slot_released"] = True
                _INPROC_SEM.release()
                _INPROC_ZOMBIES += 1
            zombies_now = _INPROC_ZOMBIES
        info.update(elapsed_ms=ms, source="timeout",
                    inproc_zombies=zombies_now)
        return _synthetic(
            "TIMEOUT", "插件 %s 超过 %ss 未返回（进程内模式已放弃等待）" % (name, budget),
            "缩小问题范围后重试；反复超时说明该插件不适合进程内模式，"
            "用 PLATFORM_INPROC=0 切回子进程隔离",
            name, ms, zombies=zombies_now), info

    if "err" in holder:
        info.update(elapsed_ms=ms, source="inproc_error")
        return _synthetic("INTERNAL", str(holder["err"]),
                          "看 stderr 定位插件内部异常；必要时切回子进程模式",
                          name, ms), info

    env = holder.get("env")
    info["elapsed_ms"] = ms
    if not isinstance(env, dict) or "ok" not in env:
        return _synthetic("INTERNAL", "插件 %s 返回的不是合法信封" % name,
                          "检查 pluginlib.guarded 是否生效", name, ms), info
    meta = env.setdefault("meta", {})
    if not isinstance(meta, dict):
        meta = env["meta"] = {}
    meta.setdefault("plugin", name)
    meta["orchestrator_proc_ms"] = ms
    meta["orchestrator_inproc"] = True
    return env, info


def run(record, params, timeout_s=DEFAULT_TIMEOUT, dry_run=False, plugins_root=None,
        inproc=False):
    """调一个插件。返回 (envelope, info)。

    inproc=False（默认）：起子进程，崩溃/挂死不影响主进程，代价 ~0.1s。
    inproc=True：进程内直调，省掉启动与重复 import；平台常驻服务用这个。
    """
    name = getattr(record, "name", None) or getattr(record, "dir_name", "?")
    dir_name = getattr(record, "dir_name", name)
    if inproc:
        return _run_inproc(record, params, timeout_s, dry_run=dry_run,
                           plugins_root=plugins_root)
    pkg = "plugins.%s.cli" % dir_name
    cmd = [python_exe(), "-m", pkg, "run", "--stdin"]
    pkg_root = package_root(record, plugins_root)
    cwd = _cwd_for(pkg_root)
    info = {"name": name, "dir_name": dir_name, "cmd": subprocess.list2cmdline(cmd),
            "cwd": cwd, "pkg_root": pkg_root, "timeout_s": timeout_s,
            "exit_code": None, "elapsed_ms": 0, "proc_ms": 0,
            "stderr_tail": "", "source": "subprocess"}

    if dry_run:
        info["source"] = "dry_run"
        return {"ok": True, "data": {"dry_run": True, "cmd": info["cmd"]},
                "meta": {"elapsed_ms": 0, "plugin": name, "version": "?"}}, info

    cli_py = os.path.join(record.dir, "cli.py")
    if not os.path.exists(cli_py):
        info["source"] = "synthetic"
        env = _synthetic("INTERNAL", "插件 %s 还没有 cli.py" % name,
                         "该插件尚未实现，先直接回答用户或稍后重试", name, 0)
        return env, info

    payload = json.dumps(params or {}, ensure_ascii=False)
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=cwd, env=_child_env(pkg_root),
                           input=payload, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout_s)
    except subprocess.TimeoutExpired as e:
        ms = int((time.time() - t0) * 1000)
        info.update(exit_code=None, elapsed_ms=ms, source="timeout",
                    stderr_tail=_tail((e.stderr or "") if isinstance(e.stderr, str) else ""))
        return _synthetic("TIMEOUT", "插件 %s 超过 %ss 未返回" % (name, timeout_s),
                          "缩小问题范围后重试，或检查数据库连接", name, ms), info
    except FileNotFoundError as e:
        ms = int((time.time() - t0) * 1000)
        info.update(exit_code=None, elapsed_ms=ms, source="spawn_failed")
        return _synthetic("INTERNAL", "无法启动子进程: %s" % e,
                          "检查 ORCH_PYTHON 是否指向可用的 Python", name, ms), info
    except Exception as e:  # noqa: BLE001 兜底：分发层永不抛给上层
        ms = int((time.time() - t0) * 1000)
        info.update(exit_code=None, elapsed_ms=ms, source="spawn_failed")
        return _synthetic("INTERNAL", "%s: %s" % (type(e).__name__, e),
                          "检查子进程环境", name, ms), info

    ms = int((time.time() - t0) * 1000)
    info["exit_code"] = p.returncode
    info["elapsed_ms"] = ms
    info["stderr_tail"] = _tail(p.stderr)

    env = _parse_envelope(p.stdout)
    if env is None:
        info["source"] = "bad_stdout"
        return _synthetic(
            "INTERNAL",
            "插件 %s 退出码 %s，stdout 没有合法信封" % (name, p.returncode),
            "看 stderr 定位插件内部异常；不要重试同样参数",
            name, ms, stdout_tail=_tail(p.stdout, 400)), info

    info["source"] = "subprocess"
    meta = env.setdefault("meta", {})
    if not isinstance(meta, dict):
        meta = env["meta"] = {}
    meta.setdefault("plugin", name)
    meta["orchestrator_proc_ms"] = ms        # 含解释器启动的墙钟
    meta["orchestrator_exit_code"] = p.returncode
    return env, info


def describe(record, timeout_s=30, plugins_root=None):
    """调插件的 describe，返回 (manifest or None, info)。用于交叉校验 manifest。"""
    name = getattr(record, "name", "?")
    pkg_root = package_root(record, plugins_root)
    cmd = [python_exe(), "-m", "plugins.%s.cli" % getattr(record, "dir_name", name),
           "describe"]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=_cwd_for(pkg_root), env=_child_env(pkg_root),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout_s)
    except Exception as e:  # noqa: BLE001
        return None, {"name": name, "error": "%s: %s" % (type(e).__name__, e),
                      "elapsed_ms": int((time.time() - t0) * 1000)}
    info = {"name": name, "exit_code": p.returncode,
            "elapsed_ms": int((time.time() - t0) * 1000),
            "stderr_tail": _tail(p.stderr, 300)}
    try:
        return json.loads(p.stdout.strip().splitlines()[-1]), info
    except Exception:  # noqa: BLE001
        info["error"] = "describe 输出不是 JSON"
        return None, info
