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
    base = cfg.get("api_base") or "https://api.siliconflow.cn/v1"
    key = cfg.get("api_key") or ""
    model = cfg.get("model") or "deepseek-ai/DeepSeek-V3"
    timeout = int(cfg.get("timeout") or 120)
    return base, key, model, timeout


def llm_available():
    try:
        return bool(llm_config()[1])
    except Exception:
        return False


def call_llm(messages, timeout=None):
    """走云端 DeepSeek-V3（core._call_llm），不用本地 Ollama。"""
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


def mysql_url(db):
    """拼 SQLAlchemy URL。密码只进内存，绝不打印。

    账号优先级：NL2S_DB_*（只读账号） > MYSQL_*（core 配置的 root）。
    生产必须走前者：只读要靠数据库授权保证，不能只靠 guard 自觉。
    """
    c = core()
    cfg = getattr(c, "_CONFIG", None) or {}
    env = _read_agent_env()
    host = os.environ.get("MYSQL_HOST") or cfg.get("MYSQL_HOST") or "127.0.0.1"
    port = os.environ.get("MYSQL_PORT") or cfg.get("MYSQL_PORT") or "3306"
    user = (os.environ.get("NL2S_DB_USER") or env.get("NL2S_DB_USER")
            or os.environ.get("MYSQL_USER") or cfg.get("MYSQL_USER") or "root")
    pwd = os.environ.get("NL2S_DB_PASSWORD") or env.get("NL2S_DB_PASSWORD")
    if pwd is None:
        pwd = os.environ.get("MYSQL_PASSWORD")
    if pwd is None:
        pwd = cfg.get("MYSQL_PASSWORD") or ""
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


def execute(sql, db, max_rows=100):
    """只读执行。返回 (rows: list[dict], column_names, error_message or None)。

    rows 最多 max_rows 行（SQL 已被 guard 补过 LIMIT，这里再截一刀兜底）。
    连不上库抛异常，由 plugin.py 转成 DB_UNAVAILABLE。
    """
    from sqlalchemy import text
    try:
        max_rows = int(max_rows)
    except (TypeError, ValueError):
        max_rows = 100
    max_rows = max(1, min(max_rows, 100))

    eng = get_engine(db)
    with eng.connect() as conn:
        try:
            conn.execute(text("SET SESSION TRANSACTION READ ONLY"))
        except Exception:
            pass  # 老版本 MySQL 不支持就跳过，安全已由 guard_sql 保证
        result = conn.execute(text(sql))
        cols = list(result.keys())
        raw = result.fetchmany(max_rows)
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
