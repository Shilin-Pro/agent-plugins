# -*- coding: utf-8 -*-
"""阶段 d：只读执行 SELECT，返回 JSON 安全化的 list[dict]。

- 复用 <excel2mysql>/excel2mysql.py 的配置加载与 _call_llm，不重写连接逻辑；
- 只读：连接后先 SET SESSION TRANSACTION READ ONLY（MySQL 5.7+/8.0 生效），
  并只执行经 guard_sql 校验过的语句；
- 结果 JSON 安全化：Decimal → float，date/datetime/time → ISO 字符串，
  bytes → utf-8 字符串，其它未知类型 → str。
"""
import datetime
import decimal
import json
import os
import sys
import threading

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.dirname(os.path.dirname(_HERE))       # agent-plugins/
# excel2mysql 与本项目同级。换机器/换目录时用环境变量覆盖，不要改代码。
CORE_PATH = (os.environ.get("EXCEL2MYSQL_DIR")
             or os.environ.get("E2S_CORE_DIR")
             or os.path.join(os.path.dirname(_AGENT_ROOT), "excel2mysql"))

_CORE = None


def core():
    """惰性导入 excel2mysql 复用其 .env 配置与 _call_llm。"""
    global _CORE
    if _CORE is None:
        if CORE_PATH not in sys.path:
            sys.path.insert(0, CORE_PATH)
        import excel2mysql as _m
        _CORE = _m
    return _CORE


def llm_config():
    """返回 (api_base, api_key, model, timeout)，不打印任何密钥。"""
    c = core()
    cfg = getattr(c, "LLM_CONFIG", None) or {}
    base = cfg.get("api_base") or "https://api.deepseek.com"
    key = cfg.get("api_key") or ""
    model = cfg.get("model") or "deepseek-flash"
    timeout = int(cfg.get("timeout") or 120)
    return base, key, model, timeout


def llm_available():
    try:
        return bool(llm_config()[1])
    except Exception:
        return False


def call_llm(messages, timeout=None):
    """走云端 DeepSeek V4.1 Flash（deepseek-flash）（core._call_llm），不用本地 Ollama。"""
    c = core()
    if timeout:
        return c._call_llm(messages, timeout=timeout)
    return c._call_llm(messages)


def _read_agent_env():
    """读 agent-plugins/.env，只补缺、不覆盖已有环境变量。

    为什么要单独读：excel2mysql 的 core 只认 MYSQL_* 前缀，而 nl2s 要用的
    只读账号是 NL2S_DB_*，两者不能混。没这个文件时返回 {}，行为与以前完全一致。
    """
    out = {}
    p = os.path.join(_AGENT_ROOT, ".env")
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
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _fallback_allowed():
    """是否允许回退到 MYSQL_*（root）。

    默认**不允许**。审计 P1 #5：静默回退 root 会让"漏配 .env"从只读变成
    root 查数，而且没有任何告警——这是权限模型上最危险的一种"方便"。
    本地演示确实需要时，显式设 `NL2S_ALLOW_ROOT_FALLBACK=1`。
    """
    return (os.environ.get("NL2S_ALLOW_ROOT_FALLBACK")
            or _read_agent_env().get("NL2S_ALLOW_ROOT_FALLBACK") or ""
            ).strip().lower() in ("1", "true", "yes", "on")


def nl2s_credentials():
    """返回 (user, password, kind)。kind = nl2s / root-fallback。

    NL2S_DB_* 缺失且未显式允许回退时直接抛错，让"配置漏了"在启动阶段暴露，
    而不是等一条查询用 root 跑完才发现。
    """
    env = _read_agent_env()
    user = (os.environ.get("NL2S_DB_USER") or env.get("NL2S_DB_USER") or "").strip()
    pwd = os.environ.get("NL2S_DB_PASSWORD")
    if pwd is None:
        pwd = env.get("NL2S_DB_PASSWORD")
    if user and pwd is not None:
        return user, pwd, "nl2s"

    if not _fallback_allowed():
        raise RuntimeError(
            "缺少只读账号配置 NL2S_DB_USER / NL2S_DB_PASSWORD"
            "（agent-plugins/.env 或环境变量）。已拒绝回退到 MYSQL_*（root）——"
            "那会让只读查询变成 root 查询。确实需要本地演示时，"
            "显式设置 NL2S_ALLOW_ROOT_FALLBACK=1。")

    c = core()
    cfg = getattr(c, "_CONFIG", None) or {}
    user = os.environ.get("MYSQL_USER") or cfg.get("MYSQL_USER") or "root"
    pwd = os.environ.get("MYSQL_PASSWORD")
    if pwd is None:
        pwd = cfg.get("MYSQL_PASSWORD") or ""
    import sys
    sys.stderr.write(
        "[nl2s.db] 警告：正在用 MYSQL_*（%s）查数，不是只读账号。"
        "仅限本地演示，生产必须配 NL2S_DB_*。\n" % user)
    return user, pwd, "root-fallback"


def mysql_url(db):
    """拼 SQLAlchemy URL。密码只进内存，绝不打印。

    账号优先级：NL2S_DB_*（只读账号） > MYSQL_*（需显式开启回退）。
    生产必须走前者：只读要靠数据库授权保证，不能只靠 guard 自觉。
    """
    env = _read_agent_env()
    host = (os.environ.get("MYSQL_HOST") or env.get("MYSQL_HOST") or "")
    port = (os.environ.get("MYSQL_PORT") or env.get("MYSQL_PORT") or "")
    user, pwd, _kind = nl2s_credentials()
    if not host or not port:
        c = core()
        cfg = getattr(c, "_CONFIG", None) or {}
        host = host or cfg.get("MYSQL_HOST") or "127.0.0.1"
        port = port or cfg.get("MYSQL_PORT") or "3306"
    from urllib.parse import quote_plus
    return "mysql+pymysql://%s:%s@%s:%s/%s?charset=utf8mb4" % (
        quote_plus(user), quote_plus(pwd), host, port, db)


_ENGINES = {}
_ENGINE_LOCK = threading.Lock()


def get_engine(db):
    """进程级 engine 缓存。

    改之前每次查询都 create_engine()，连接池等于没有：实测首次建连 ~600ms，
    第二次还要重来。常驻进程里缓存 engine 后，第二次起只花 ~40ms。
    子进程模式下每个进程各有一份池，也不会更差。
    """
    eng = _ENGINES.get(db)
    if eng is not None:
        return eng
    with _ENGINE_LOCK:
        eng = _ENGINES.get(db)
        if eng is None:
            from sqlalchemy import create_engine
            eng = create_engine(mysql_url(db), pool_pre_ping=True,
                                pool_recycle=300, pool_size=5, max_overflow=5)
            _ENGINES[db] = eng
    return eng


def dispose_all():
    """测试/重启用：关掉所有连接池。"""
    with _ENGINE_LOCK:
        for eng in _ENGINES.values():
            try:
                eng.dispose()
            except Exception:  # noqa: BLE001
                pass
        _ENGINES.clear()


SYSTEM_DBS = ("information_schema", "mysql", "performance_schema", "sys")


def list_databases():
    """扫描 MySQL 服务器上真实存在的库（SHOW DATABASES），排除系统库。

    为什么不用 catalog 目录当数据源：catalog 只记录"导入过语义层的库"，
    和服务器实况会漂移；以前 /api/dbs 还误把 catalog 当"每库一个子目录"
    来 list，接口永远返回空、前端下拉框只剩「自动识别」（2026-11-19 用户反馈）。
    连不上返回 []，调用方自行降级。一次性扫描用完即弃，不进 engine 缓存。
    """
    try:
        from sqlalchemy import create_engine, text
        eng = create_engine(mysql_url(""), pool_pre_ping=True)
        try:
            with eng.connect() as conn:
                rows = conn.execute(text("SHOW DATABASES")).fetchall()
        finally:
            eng.dispose()
        return sorted(str(r[0]) for r in rows
                      if r[0] not in SYSTEM_DBS
                      and not str(r[0]).startswith("_"))
    except Exception:  # noqa: BLE001 — 连不上/配置缺失都降级为空，前端有回退
        return []


def json_safe(v):
    """把 MySQL 返回的类型转成 json.dumps 能吃的类型。"""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat(sep=" ") if isinstance(v, datetime.datetime) else v.isoformat()
    if isinstance(v, datetime.timedelta):
        return str(v)
    if isinstance(v, (bytes, bytearray)):
        try:
            return v.decode("utf-8")
        except UnicodeDecodeError:
            return v.hex()
    if isinstance(v, (list, tuple)):
        return [json_safe(x) for x in v]
    if isinstance(v, dict):
        return {str(k): json_safe(x) for k, x in v.items()}
    return str(v)


_WARNED = set()


def _warn_once(key, msg):
    if key in _WARNED:
        return
    _WARNED.add(key)
    sys.stderr.write("[nl2s.db] " + msg + "\n")


def _query_timeout_ms():
    try:
        return max(1000, int(os.environ.get("NL2S_QUERY_TIMEOUT_MS") or 15000))
    except (TypeError, ValueError):
        return 15000


def _apply_session_guards(conn):
    """每次取到连接后设置会话级护栏。

    1. 事务只读：真实边界仍是 GRANT，这层是纵深防御；
    2. 执行超时：大表全扫会占满连接池，MAX_EXECUTION_TIME 让它在数据库侧
       自己断掉，而不是等 HTTP 侧超时（审计 C7）。

    失败不再静默 pass：老版本/MariaDB 不支持时打一次告警，别让"以为开了"
    变成"其实没开"。
    """
    from sqlalchemy import text
    try:
        conn.execute(text("SET SESSION TRANSACTION READ ONLY"))
    except Exception as e:  # noqa: BLE001
        _warn_once("ro", "SET SESSION TRANSACTION READ ONLY 失败（%s: %s），"
                         "只读边界仅剩数据库授权" % (type(e).__name__, e))
    try:
        conn.execute(text("SET SESSION MAX_EXECUTION_TIME=%d" % _query_timeout_ms()))
    except Exception as e:  # noqa: BLE001
        _warn_once("met", "SET SESSION MAX_EXECUTION_TIME 失败（%s），"
                          "长查询不会被数据库侧中断" % type(e).__name__)


# 单次取回的行数硬上限。以前写死在 execute() 里的 `min(max_rows, 100)` 是一个
# **静默截断**：guard 允许到 1000 行、调用方传 500/1000，落到这里全被砍成 100，
# 而且不回报任何标志。实测后果：
#   - catalog_fresh 查 information_schema 只拿到前 100 列 → 报"表已不存在 / 列已不存在"
#     的假警报（真实 15 表 150 列，工具只看见 9 表 100 列）；
#   - 明细类问句把 300 行砍成 100 行，界面上看不出被砍过。
# 现在：上限提到 1000（与 guard 对齐），并且**越界一定回报**，不再静默。
MAX_FETCH_ROWS = 1000


def execute(sql, db, max_rows=100, truncation=None):
    """只读执行。返回 (rows: list[dict], column_names, error_message or None)。

    rows 最多 max_rows 行，且硬上限 MAX_FETCH_ROWS(1000)（SQL 已被 guard 补过
    LIMIT，这里再截一刀兜底）。连不上库抛异常，由 plugin.py 转成 DB_UNAVAILABLE。

    截断透明（2026-11-23）
    ---------------------
    多取一行来"探测"是否还有数据：取满 max_rows 且还能再取到第 max_rows+1 行，
    说明结果被截断了。此时：
      - 传入 truncation(dict) 时，把 {"truncated": True, "row_limit": n} 写进去；
      - 否则往 stderr 打一行告警（至少日志里看得见，不再是彻底无声）。
    调用方不做任何事也能保住旧签名——旧的三元组解包依然成立。
    """
    from sqlalchemy import text
    try:
        max_rows = int(max_rows)
    except (TypeError, ValueError):
        max_rows = 100
    max_rows = max(1, min(max_rows, MAX_FETCH_ROWS))

    eng = get_engine(db)
    with eng.connect() as conn:
        _apply_session_guards(conn)
        result = conn.execute(text(sql))
        cols = list(result.keys())
        # 多取一行用于探测；实际返回仍裁到 max_rows。
        raw = result.fetchmany(max_rows + 1)
    truncated = len(raw) > max_rows
    if truncated:
        raw = raw[:max_rows]
    if truncated:
        if truncation is not None:
            truncation["truncated"] = True
            truncation["row_limit"] = max_rows
        else:
            _warn_once("trunc:%s:%d" % (db, max_rows),
                       "结果被截断：只取到前 %d 行（db=%s）。"
                       "需要全量请调大 max_rows 或缩小查询范围。" % (max_rows, db))
    rows = [{c: json_safe(v) for c, v in zip(cols, r)} for r in raw]
    return rows, cols, None


def ping(db):
    """健康检查：返回 (ok, 错误信息)。"""
    try:
        from sqlalchemy import text
        eng = get_engine(db)
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, None
    except Exception as e:  # noqa: BLE001
        return False, "%s: %s" % (type(e).__name__, e)
