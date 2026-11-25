# -*- coding: utf-8 -*-
"""平台存储层：会话 / 消息 / 操作审计。SQLite，零外部依赖。"""
import json
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  title TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT,
  meta TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_sess ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  plugin TEXT,
  action TEXT,
  params TEXT,
  ok INTEGER,
  detail TEXT,
  elapsed_ms INTEGER,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit(created_at DESC);

-- v2: 用户与角色
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  dept TEXT,
  role TEXT NOT NULL,              -- boss / analyst / cs / ops
  password_hash TEXT,             -- PBKDF2；空值表示还没设口令
  created_at REAL NOT NULL
);
-- v2: 插件使用日志（比 audit 更细，专门给分析用）
CREATE TABLE IF NOT EXISTS usage_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT,
  dept TEXT,
  role TEXT,
  session_id TEXT,
  plugin TEXT,
  intent TEXT,                     -- 归一化后的意图关键词
  question TEXT,                   -- 用户原话
  q_norm TEXT DEFAULT '',          -- v7: 同义归一问句（频次统计的唯一计数键）。
                                   -- 为什么必须有：top_questions 曾按原文 GROUP BY，
                                   -- 换个问法频次就断了——缓存准入阈值和沉淀候选
                                   -- 都因此失灵。归一化在 log_usage 写入时算好，
                                   -- 计数方（准入/候选）只查不算，一份计数两个消费者。
  ok INTEGER,
  error_code TEXT,
  elapsed_ms INTEGER,
  llm_hops INTEGER,
  prompt_chars INTEGER,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_time ON usage_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_plugin ON usage_log(plugin);

-- v2: 查询沉淀（高频问题 -> 固化模板候选）
CREATE TABLE IF NOT EXISTS saved_query (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  db TEXT,
  sql_text TEXT,
  question TEXT,
  hits INTEGER DEFAULT 0,
  created_by TEXT,
  created_at REAL NOT NULL
);

-- v3: 查询知识库（沉淀的 SQL 模式，命中可跳过 LLM）
CREATE TABLE IF NOT EXISTS query_pattern (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  question TEXT NOT NULL,
  question_norm TEXT NOT NULL,
  db TEXT,
  sql_text TEXT NOT NULL,
  tables TEXT,
  plugin TEXT,
  hit_count INTEGER DEFAULT 0,
  success_count INTEGER DEFAULT 0,
  fail_count INTEGER DEFAULT 0,
  verified INTEGER DEFAULT 0,
  stale INTEGER DEFAULT 0,
  creator TEXT,
  created_at REAL NOT NULL,
  last_used REAL,
  sql_fp TEXT,
  data_version TEXT,              -- catalog 版本：重新导入后旧模式自动失效
  scope TEXT,                     -- 角色范围：避免跨角色复用别人沉淀的 SQL
  -- 2026-11-24：按表指纹失效。只改到无关表时，用不到这些表的缓存不必作废。
  tables_fp TEXT,
  -- v6: 乐观锁 + 写入时间。为什么不是只靠 sql_fp 比较：
  -- "改成 A → 改成 B → 又改回 A" 指纹会相同，但中间确实有人动过。
  -- 版本号每次写自增，回退时用 WHERE version=? 才能识别这种中间态。
  version INTEGER NOT NULL DEFAULT 1,
  updated_at REAL DEFAULT 0
);
-- 唯一键必须带 scope：同一句问题在不同角色下可能是不同的口径（行级权限前必须收口）。
-- 老库是 (question_norm, db)，_migrate 会重建这个索引。
CREATE UNIQUE INDEX IF NOT EXISTS uq_qp ON query_pattern(question_norm, db, scope);
-- 注意：idx_qp_fp 不能放这里。
-- 老库里 query_pattern 没有 sql_fp 列，CREATE INDEX 会在 _migrate 补列之前就报错
-- （实测踩过：no such column: sql_fp，服务直接起不来）。
-- 它放在 _migrate 末尾建。
CREATE INDEX IF NOT EXISTS idx_qp_hits ON query_pattern(hit_count DESC);

-- v3: 缓存命中流水（算加速比）
CREATE TABLE IF NOT EXISTS cache_event (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id TEXT,
  pattern_id INTEGER,
  question TEXT,
  matched_by TEXT,
  ok INTEGER,
  saved_ms INTEGER,
  created_at REAL NOT NULL
);

-- v4: 采集监控（每次尝试都记一条，成功/跳过/失败都留痕）
-- 为什么要单独一张表：之前采集全是裸 return，静默失败看不出来。
CREATE TABLE IF NOT EXISTS harvest_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  plugin TEXT,
  question TEXT,
  status TEXT NOT NULL,
  reason TEXT,
  detail TEXT,
  pattern_id INTEGER,
  elapsed_ms INTEGER,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_harvest_time ON harvest_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_harvest_status ON harvest_log(status);

-- v5: 登录会话（角色只从服务端会话取，绝不从请求体取）
CREATE TABLE IF NOT EXISTS web_session (
  token TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  created_at REAL NOT NULL,
  last_seen REAL NOT NULL,
  expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ws_user ON web_session(user_id);
CREATE INDEX IF NOT EXISTS idx_ws_exp ON web_session(expires_at);

-- v6: 会话轮次轨迹（热库）。失败轮次也要留 SQL/错误码/模型版本，供排障与审计。
CREATE TABLE IF NOT EXISTS turn_trace (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  turn_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  turn_seq INTEGER NOT NULL DEFAULT 0,
  trace_id TEXT,
  user_id TEXT,
  role TEXT,
  status TEXT NOT NULL,
  plugin TEXT,
  action TEXT,
  question TEXT,
  llm_text TEXT,
  decision TEXT,
  params TEXT,
  sql_text TEXT,
  sql_source TEXT,
  row_count INTEGER DEFAULT 0,
  error_code TEXT,
  error_detail TEXT,
  repair_attempts INTEGER DEFAULT 0,
  llm_hops INTEGER DEFAULT 0,
  model TEXT,
  prompt_chars INTEGER DEFAULT 0,
  -- v8: token 记账。prompt_chars 只能估"喂进去多少字"，
  -- 算不出钱；成本核算必须按 token。缺失时按 0 存，不写 NULL。
  prompt_tokens INTEGER DEFAULT 0,
  completion_tokens INTEGER DEFAULT 0,
  total_tokens INTEGER DEFAULT 0,
  elapsed_ms INTEGER DEFAULT 0,
  history_hash TEXT,
  answer TEXT,
  created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_turn_id ON turn_trace(turn_id);
CREATE INDEX IF NOT EXISTS idx_turn_sess ON turn_trace(session_id, turn_seq);
CREATE INDEX IF NOT EXISTS idx_turn_time ON turn_trace(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_turn_status ON turn_trace(status);

-- v7: 待确认写操作（落库）。
-- 以前 gate.Gate 只在进程内存里放 dict，服务重启就丢：用户看到确认卡片，
-- 服务重启后点「确认」得到"不存在或已过期"，而数据库其实一次都没写。
-- 状态机：PENDING -> EXECUTING -> SUCCEEDED/FAILED；PENDING -> CANCELLED/EXPIRED。
-- 用 status 做条件更新来"抢占"，保证同一个 pid 只能被执行一次（幂等）。
CREATE TABLE IF NOT EXISTS confirm_task (
  id TEXT PRIMARY KEY,
  session_id TEXT,
  plugin TEXT NOT NULL,
  question TEXT,
  params TEXT NOT NULL,
  preview TEXT,
  operator TEXT,
  status TEXT NOT NULL DEFAULT 'PENDING',
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  confirmed_by TEXT,
  started_at REAL,
  finished_at REAL,
  result TEXT
);

CREATE TABLE IF NOT EXISTS knowledge_card (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT,
  db_name TEXT DEFAULT '',
  question TEXT DEFAULT '',
  sql_text TEXT DEFAULT '',
  category TEXT DEFAULT '',
  kind TEXT DEFAULT 'rule',
  text TEXT DEFAULT '',
  evidence TEXT DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'clarifying',
  rounds INTEGER NOT NULL DEFAULT 0,
  conflict INTEGER NOT NULL DEFAULT 0,
  created_by TEXT DEFAULT '',
  created_at REAL,
  updated_at REAL,
  updated_by TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_kc_status ON knowledge_card(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_ct_status ON confirm_task(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_ct_sess ON confirm_task(session_id, created_at DESC);

-- v5: 知识沉淀变更日志（审批/整族修复/回退都可回溯、可回滚）
-- 为什么单独建表而不是只写 audit：audit 的 params 是无结构 TEXT，
-- 回退需要精确的 before_sql/before_fp/before_stale/before_verified 四个字段，
-- 用结构化列才能一条 SQL 恢复，且能按 batch_id 整批回滚。
CREATE TABLE IF NOT EXISTS pattern_change_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id TEXT NOT NULL,
  card_id INTEGER,
  pattern_id INTEGER NOT NULL,
  action TEXT NOT NULL,
  actor TEXT DEFAULT '',
  before_sql TEXT,
  before_fp TEXT,
  before_verified INTEGER DEFAULT 0,
  before_stale INTEGER DEFAULT 0,
  after_sql TEXT,
  after_fp TEXT,
  after_verified INTEGER DEFAULT 0,
  after_stale INTEGER DEFAULT 0,
  ok INTEGER DEFAULT 1,
  detail TEXT DEFAULT '',
  created_at REAL NOT NULL,
  -- v6: 回退印记。为什么不在 detail 里拼 "回退 log#N"：
  -- 那是自由文本，log#1 会被 log#12 前缀命中，静默跳过回退还返回成功。
  -- 印记是结构化状态，WHERE reverted=0 本身就是幂等锁。
  reverted INTEGER NOT NULL DEFAULT 0,
  reverted_at REAL DEFAULT 0,
  reverts_log_id INTEGER DEFAULT 0,
  before_version INTEGER DEFAULT 0,
  after_version INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pcl_batch ON pattern_change_log(batch_id);
CREATE INDEX IF NOT EXISTS idx_pcl_card ON pattern_change_log(card_id);
CREATE INDEX IF NOT EXISTS idx_pcl_pid ON pattern_change_log(pattern_id);
-- 注意：idx_pcl_open(reverted, action) 不能放这里。
-- 老库的 pattern_change_log 已经存在（CREATE IF NOT EXISTS 不会补列），
-- 直接在 SCHEMA 里建依赖新列的索引会让 executescript 整段失败 → 服务起不来。
-- 由 _migrate 补完列之后再建。
"""


def _migrate(conn):
    """给老库补列。SQLite 不支持 ADD COLUMN IF NOT EXISTS，只能先查。"""
    def cols(table):
        try:
            return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table).fetchall()}
        except Exception:
            return set()
    for table, add in (("knowledge_card", [("updated_by", "TEXT")]),
                       ("audit", [("user_id", "TEXT"), ("dept", "TEXT"),
                                  ("role", "TEXT"), ("error_code", "TEXT")]),
                       # v7：频次计数键。老库没有这列的话，准入阈值和沉淀候选
                       # 的归一化计数全部查空 → 高频问题永远入不了缓存。
                       ("usage_log", [("q_norm", "TEXT DEFAULT ''")]),
                       ("sessions", [("user_id", "TEXT")]),
                       ("users", [("password_hash", "TEXT")]),
                       # 老库补 token 列：不补的话 add_turn_trace 的 INSERT 会因
                       # 列不存在整条失败，轨迹直接丢（比没有成本数据严重得多）。
                       ("turn_trace", [("prompt_tokens", "INTEGER DEFAULT 0"),
                                       ("completion_tokens", "INTEGER DEFAULT 0"),
                                       ("total_tokens", "INTEGER DEFAULT 0")]),
                       ("query_pattern", [("sql_fp", "TEXT"),
                                          ("data_version", "TEXT"),
                                          ("scope", "TEXT"),
                                          ("tables_fp", "TEXT"),
                                          # v6：老库补乐观锁/时间列。不补的话
                                          # apply_pattern_change 的 WHERE version=?
                                          # 会整条失败 → 审批写不进去（比没有版本更糟）。
                                          ("version", "INTEGER NOT NULL DEFAULT 1"),
                                          ("updated_at", "REAL DEFAULT 0")]),
                       # v6：老库的变更日志没有回退印记列，回退会直接报 no such column。
                       ("pattern_change_log",
                        [("reverted", "INTEGER NOT NULL DEFAULT 0"),
                         ("reverted_at", "REAL DEFAULT 0"),
                         ("reverts_log_id", "INTEGER DEFAULT 0"),
                         ("before_version", "INTEGER DEFAULT 0"),
                         ("after_version", "INTEGER DEFAULT 0")])):
        have = cols(table)
        for name, typ in add:
            if name not in have:
                try:
                    conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, typ))
                except Exception:
                    pass
    # 补列之后才能建依赖该列的索引
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_qp_fp ON query_pattern(sql_fp)")
    except Exception:
        pass
    try:
        # 依赖 v6 的 reverted 列：必须在上面 ALTER 之后建，否则老库直接报
        # "no such column: reverted"，整段 executescript 中断 → 服务起不来。
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pcl_open"
                     " ON pattern_change_log(reverted, action)")
    except Exception:
        pass
    try:
        # 依赖 v7 的 q_norm 列，同上：必须在 ALTER 之后。准入阈值每次成功
        # 查询都要 COUNT 一次，没索引的话 usage_log 越大这步越慢。
        conn.execute("CREATE INDEX IF NOT EXISTS idx_usage_norm"
                     " ON usage_log(q_norm)")
    except Exception:
        pass
    _migrate_unique_scope(conn)


def _migrate_unique_scope(conn):
    """把 query_pattern 的唯一键从 (question_norm, db) 换成 (question_norm, db, scope)。

    为什么要换：唯一键不含 scope 时，同一句问题不同角色会互相覆盖——
    当前表现为缓存命中率抖动，一旦加行级权限就变成越权（审计 P1 #11）。

    老库已有同名索引，`CREATE ... IF NOT EXISTS` 不会改定义，必须先 DROP。
    DROP 后如果历史数据里已有 (norm, db, scope) 重复行，唯一索引建不起来；
    这时退化成非唯一索引，应用层的 harvest 仍会先查重，不会立刻产生脏数据，
    但要在日志里明确告警。
    """
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_qp'"
        ).fetchone()
        cur = (row["sql"] if row is not None else "") or ""
        if "scope" in cur:
            return
        conn.execute("DROP INDEX IF EXISTS uq_qp")
        conn.execute(
            "CREATE UNIQUE INDEX uq_qp ON query_pattern(question_norm, db, scope)")
    except Exception as e:  # noqa: BLE001
        try:
            conn.execute("DROP INDEX IF EXISTS uq_qp")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS uq_qp ON query_pattern"
                "(question_norm, db, scope)")
        except Exception:
            pass
        import sys
        sys.stderr.write(
            "[store] uq_qp 唯一索引重建失败（%s: %s），已退化为普通索引；"
            "建议清理 query_pattern 重复行后重启\n" % (type(e).__name__, e))


def _env_float(name):
    """读一个可选的浮点环境变量。没配/配错返回 None（不是 0）。

    区分 None 与 0 很重要：价格没配时不能算出"0 元"，
    那会让看板看起来"不花钱"，比没有数据更危险。
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _confirm_row(r):
    """把 confirm_task 的一行转成 dict，并把 JSON 字段还原。

    对外保持和旧 Gate 队列一致的结构（id/session_id/plugin/question/
    params/preview/operator/created_at），server.py 与前端不用改字段名。
    """
    if r is None:
        return None
    d = dict(r)
    for k in ("params", "preview", "result"):
        v = d.get(k)
        if isinstance(v, str) and v:
            try:
                d[k] = json.loads(v)
            except (ValueError, TypeError):
                pass
    d["expires_in"] = max(0, int((d.get("expires_at") or 0) - time.time()))
    return d


SESSION_TITLE_MAX = 40
# 这些是"还没问过问题"的占位标题，首条用户消息到达后可以被替换。
# 用户自己起的同名标题会被覆盖，这是可接受的：含义本来就等同于没起名。
SESSION_TITLE_PLACEHOLDERS = ("新会话", "新对话", "新任务", "未命名对话")

_TITLE_GUARD_SQL = (
    "UPDATE sessions SET title=? WHERE id=? AND "
    "(title IS NULL OR TRIM(title)='' OR title IN (%s))"
    % ",".join("?" * len(SESSION_TITLE_PLACEHOLDERS))
)


def _is_placeholder_title(title):
    return (not title) or str(title).strip() in SESSION_TITLE_PLACEHOLDERS


def session_title_from_text(text, limit=SESSION_TITLE_MAX):
    """把首条用户消息压成会话标题：一行、限长，超长加省略号。"""
    if not isinstance(text, str):
        return ""
    one_line = " ".join(text.split())
    if not one_line:
        return ""
    if len(one_line) > limit:
        one_line = one_line[:limit].rstrip() + "…"
    return one_line


def _title_guard_args(title, sid):
    return (title, sid) + SESSION_TITLE_PLACEHOLDERS


class PatternConflict(Exception):
    """乐观锁冲突：要写的 pattern 已被别人改过（版本号不一致）。

    为什么要单独一类异常而不是 ValueError：
      调用方对"不存在"和"版本冲突"的处理完全不同——前者可以忽略，
      后者必须显式告知用户"这条被别人改过，不能覆盖"，
      混成一个异常会让冲突被当成普通失败静默吞掉。
    """


class _RevertSkip(Exception):
    """回退内部用的短路信号：带着 reason 跳出事务并让事务回滚。"""

    def __init__(self, reason):
        Exception.__init__(self, reason)
        self.reason = reason


class Store(object):
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # 一把锁串行化所有读写：SQLite 单写者，多连接并不会更快，
        # 只会多出「database is locked」和连接/FD 开销（审计 P1 #10）。
        self._lock = threading.RLock()
        self._conn_obj = None

        with self._lock, self._conn() as c:
            c.executescript(SCHEMA)
            _migrate(c)
        self._seed_users()
        self.prune_audit()
        self.prune_turn_traces()
        self.prune_confirm()
        self.prune_stale_patterns()

    # ---------- 连接 ----------
    def _conn(self):
        """复用一个长连接（check_same_thread=False + 锁）。

        改之前每个方法都 sqlite3.connect() 新建连接、每次连接执行一次
        `PRAGMA journal_mode=WAL`（WAL 本身有代价），一个页面 5~6 个接口就是
        5~6 次连接 + 5~6 次写。并发稍高必然 locked。
        现在：进程内一个连接，`busy_timeout` 兜底锁等待，读写都走 self._lock。
        """
        if self._conn_obj is None:
            conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._conn_obj = conn
        return self._conn_obj

    def close(self):
        """关闭长连接。只给测试收尾和进程退出用，业务请求不需要调。"""
        with self._lock:
            if self._conn_obj is not None:
                try:
                    self._conn_obj.close()
                finally:
                    self._conn_obj = None

    def recent_messages(self, sid, limit=6, role=None):
        """最近消息（新→旧）。meta 解析成 dict；供自学习取上一答。"""
        sql = ("SELECT id, role, content, meta, created_at FROM messages"
               " WHERE session_id=?")
        args = [sid]
        if role:
            sql += " AND role=?"
            args.append(role)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock, self._conn() as c:
            out = []
            for r in c.execute(sql, args):
                d = dict(r)
                try:
                    d["meta"] = json.loads(d["meta"] or "{}")
                except ValueError:
                    d["meta"] = {}
                out.append(d)
            return out

    # ---------------- 知识卡（自学习） ----------------
    def set_pattern_sql(self, pid, sql_text, sql_fp, verified=True):
        """低层写：替换 SQL 并清 stale。

        ⚠️ 不再作为业务入口（2026-11-23 审查 P2-1）：
        它不做版本校验、不写变更流水，只保留给「内部迁移 / 单测 / 兼容」。
        业务上的审批与整族修复统一走 `apply_pattern_change`，
        否则改了一条 pattern 却没有流水，回退时找不到 before 快照。

        仍然自增 version：即使有人绕过业务入口直接写，版本号也不会停滞，
        回退的 CAS 至少能识别出「中间被动过」。
        """
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE query_pattern SET sql_text=?, sql_fp=?, stale=0,"
                " verified=?, last_used=?, version=version+1, updated_at=?"
                " WHERE id=?",
                (sql_text, sql_fp, 1 if verified else 0, now, now, pid))

    # ------------- 知识沉淀写入（唯一入口，可回溯/可回退） -------------
    def apply_pattern_change(self, pid, new_sql, sql_fp, action, batch_id,
                             card_id, actor, detail="", expect_version=None,
                             verified=True, stale=False):
        """改一条 pattern 的唯一业务入口：CAS 更新 + 变更流水，**同一个事务**。

        为什么必须收成一个函数（审查 P1-2 / P2-1）：
          以前 set_pattern_sql 谁都能调、谁都不留版本号；回退时无法判断
          "当前值是不是我当初改完的那个"，只能盲写回去，会覆盖别人后来的审批。

        为什么事务边界在 store 而不是 server：
          query_pattern 与 pattern_change_log 同在 platform.db，一个连接就是一个
          事务。放在 server 里拼三次调用，中间任何一次失败都会留下
          "改了 SQL 但没流水"（不可回退）或相反的状态。

        expect_version=None 表示不校验（主 pattern 审批沿用旧语义，最后写入生效）；
        回退路径必须传版本。
        """
        now = time.time()
        pid = int(pid)
        with self._lock, self._conn() as c:
            row = c.execute("SELECT * FROM query_pattern WHERE id=?",
                            (pid,)).fetchone()
            if not row:
                raise ValueError("pattern #%s 不存在" % pid)
            before = dict(row)
            ver = int(before.get("version") or 1)
            if expect_version is not None and int(expect_version) != ver:
                raise PatternConflict(
                    "pattern #%s 版本已变（期望 %s，实际 %s）"
                    % (pid, expect_version, ver))
            cur = c.execute(
                "UPDATE query_pattern SET sql_text=?, sql_fp=?, stale=?,"
                " verified=?, version=version+1, updated_at=?, last_used=?"
                " WHERE id=? AND version=?",
                (new_sql, sql_fp or "", 1 if stale else 0,
                 1 if verified else 0, now, now, pid, ver))
            if cur.rowcount != 1:
                raise PatternConflict("pattern #%s 并发写入冲突" % pid)
            after = dict(c.execute("SELECT * FROM query_pattern WHERE id=?",
                                   (pid,)).fetchone())
            log_id = c.execute(
                "INSERT INTO pattern_change_log (batch_id,card_id,pattern_id,action,"
                "actor,before_sql,before_fp,before_verified,before_stale,after_sql,"
                "after_fp,after_verified,after_stale,before_version,after_version,"
                "ok,detail,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (batch_id or "", card_id or 0, pid, action, actor or "",
                 before.get("sql_text") or "", before.get("sql_fp") or "",
                 1 if before.get("verified") else 0,
                 1 if before.get("stale") else 0,
                 after.get("sql_text") or "", after.get("sql_fp") or "",
                 1 if after.get("verified") else 0,
                 1 if after.get("stale") else 0,
                 ver, int(after.get("version") or (ver + 1)),
                 1, (detail or "")[:500], now)).lastrowid
            return {"log_id": log_id, "before": before, "after": after,
                    "before_version": ver,
                    "after_version": int(after.get("version") or 0)}

    def revert_pattern_change(self, log_id, actor, detail=""):
        """回退一条 approve / family_fix，返回 {ok, reason, pattern_id}。

        reason 取值：
          already_reverted —— 印记已被打掉（幂等：重复回退走这里，不报错）
          conflict         —— 当前版本已不是当初改完的版本，拒绝覆盖
          not_found        —— 日志或 pattern 不存在
          not_reversible   —— 不是可回退的变更（rollback 流水 / ok=0 的失败记录）

        为什么用印记而不是查 detail（审查 P0-1）：
          旧实现 `detail.startswith("回退 log#1")` 会被 "回退 log#12" 命中，
          导致该退的没退、接口还返回成功。现在 WHERE reverted=0 是幂等锁：
          抢到就执行，抢不到就是 already_reverted，没有字符串参与判断。

        为什么 CAS 用 after_version（审查 P1-2）：
          回退只能撤销"我这一笔"，不能撤销别人后来的一笔。版本对不上就
          报 conflict 让调用方决定，而不是盲写 before 覆盖新审批。
        """
        now = time.time()
        pid = None
        try:
            with self._lock, self._conn() as c:
                row = c.execute("SELECT * FROM pattern_change_log WHERE id=?",
                                (int(log_id),)).fetchone()
                if not row:
                    raise _RevertSkip("not_found")
                log = dict(row)
                pid = log.get("pattern_id")
                if log.get("action") not in ("approve", "family_fix") \
                        or not log.get("ok"):
                    raise _RevertSkip("not_reversible")
                pat = c.execute("SELECT * FROM query_pattern WHERE id=?",
                                (pid,)).fetchone()
                if not pat:
                    raise _RevertSkip("not_found")
                # 1) 抢印记：这一句就是幂等锁（并发双击只有一个能过）
                got = c.execute(
                    "UPDATE pattern_change_log SET reverted=1, reverted_at=?"
                    " WHERE id=? AND reverted=0", (now, int(log_id)))
                if got.rowcount != 1:
                    raise _RevertSkip("already_reverted")
                cur_row = dict(pat)
                cur_ver = int(cur_row.get("version") or 1)
                after_ver = int(log.get("after_version") or 0)
                after_fp = log.get("after_fp") or ""
                # 2) 守卫：只撤自己那一笔，别人后来的改动不覆盖。
                #    先看版本；版本对不上时再看"当前内容是否仍是我当初写下的那份"。
                #    为什么要留内容兜底：先退新、后退旧的批量回退里，前一次回退
                #    已经把版本顶上去了，纯版本判断会把合法的连环回退误判成冲突；
                #    而真正的第三方改动（内容已变）依然会被拦住。
                if after_ver and cur_ver != after_ver:
                    same_state = (
                        bool(after_fp)
                        and (cur_row.get("sql_fp") or "") == after_fp
                        and int(cur_row.get("stale") or 0)
                        == int(log.get("after_stale") or 0)
                        and int(cur_row.get("verified") or 0)
                        == int(log.get("after_verified") or 0))
                    if not same_state:
                        raise _RevertSkip("conflict")
                # 3) 恢复 before 四字段，并自增版本（让后续 CAS 看见这次回退）
                upd = c.execute(
                    "UPDATE query_pattern SET sql_text=?, sql_fp=?, verified=?,"
                    " stale=?, version=version+1, updated_at=? WHERE id=?",
                    (log.get("before_sql") or "", log.get("before_fp") or "",
                     1 if log.get("before_verified") else 0,
                     1 if log.get("before_stale") else 0, now, pid))
                if upd.rowcount != 1:
                    raise _RevertSkip("conflict")
                # 4) 反向流水：action=rollback，本身不可再退
                new_id = c.execute(
                    "INSERT INTO pattern_change_log (batch_id,card_id,pattern_id,"
                    "action,actor,before_sql,before_fp,before_verified,before_stale,"
                    "after_sql,after_fp,after_verified,after_stale,before_version,"
                    "after_version,ok,detail,reverts_log_id,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (log.get("batch_id") or "", log.get("card_id") or 0, pid,
                     "rollback", actor or "",
                     log.get("after_sql") or "", log.get("after_fp") or "",
                     1 if log.get("after_verified") else 0,
                     1 if log.get("after_stale") else 0,
                     log.get("before_sql") or "", log.get("before_fp") or "",
                     1 if log.get("before_verified") else 0,
                     1 if log.get("before_stale") else 0,
                     cur_ver, cur_ver + 1, 1,
                     (detail or "回退 log#%s" % int(log_id))[:500],
                     int(log_id), now)).lastrowid
                c.execute("UPDATE pattern_change_log SET reverts_log_id=?"
                          " WHERE id=?", (new_id, int(log_id)))
                return {"ok": True, "reason": "", "pattern_id": pid,
                        "sql_text": log.get("before_sql") or "",
                        "log_id": new_id}
        except _RevertSkip as e:
            return {"ok": False, "reason": e.reason, "pattern_id": pid}

    def withdraw_card_patterns(self, card_id, actor="", detail=""):
        """撤回一张知识卡带来的全部 pattern：置失效 + 消费原变更流水。

        为什么不是"再调一次 revert"（2026-11-23 定）：
          回退只恢复 SQL 四字段，撤不掉向量库里的规则块，退完慢路径 RAG
          仍按旧卡生成——两个真源打架。撤回必须由"删块"驱动，本方法负责
          SQL 侧的对偶动作。

        与 `revert_pattern_change` 的互斥：
          这里把这张卡的 approve/family_fix 流水全部打上 reverted=1
          （消费掉），之后批量回退不会再尝试这些行，也不会出现
          "撤回了卡、回退又把旧 SQL 恢复成 verified=1"的复活。

        幂等：同一张卡第二次调用时流水已是 reverted=1，返回空列表；
        pattern 已被 prune/retire 删掉的，只消费流水、不报错。

        返回真正被置失效的 pattern_id 列表（不含已不存在的行）。
        """
        now = time.time()
        out = []
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM pattern_change_log WHERE card_id=? AND ok=1"
                " AND action IN ('approve','family_fix') AND reverted=0"
                " ORDER BY id", (int(card_id),)).fetchall()
            seen = set()
            for r in rows:
                pid = r["pattern_id"]
                # 先消费流水：即使下面 pattern 已不存在，也不该再被回退
                c.execute("UPDATE pattern_change_log SET reverted=1, reverted_at=?"
                          " WHERE id=?", (now, r["id"]))
                if pid in seen:
                    continue
                seen.add(pid)
                pat = c.execute("SELECT * FROM query_pattern WHERE id=?",
                                (pid,)).fetchone()
                if not pat:
                    continue
                before = dict(pat)
                c.execute(
                    "UPDATE query_pattern SET stale=1, verified=0,"
                    " version=version+1, updated_at=? WHERE id=?", (now, pid))
                after = dict(c.execute("SELECT * FROM query_pattern WHERE id=?",
                                       (pid,)).fetchone())
                c.execute(
                    "INSERT INTO pattern_change_log (batch_id,card_id,pattern_id,"
                    "action,actor,before_sql,before_fp,before_verified,before_stale,"
                    "after_sql,after_fp,after_verified,after_stale,before_version,"
                    "after_version,ok,detail,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("", int(card_id), pid, "withdraw", actor or "",
                     before.get("sql_text") or "", before.get("sql_fp") or "",
                     1 if before.get("verified") else 0,
                     1 if before.get("stale") else 0,
                     after.get("sql_text") or "", after.get("sql_fp") or "",
                     1 if after.get("verified") else 0,
                     1 if after.get("stale") else 0,
                     int(before.get("version") or 1),
                     int(after.get("version") or 0), 1,
                     (detail or "撤回知识卡 #%s" % int(card_id))[:500], now))
                out.append(pid)
        return out

    def get_patterns_by_ids(self, ids, include_stale=True):
        """按 id 集合精确取 pattern。

        为什么不能再用 list_query_patterns + 内存过滤（审查 P0-2）：
          那个函数的语义是「看板要看的 top-N」（ORDER BY hit_count DESC LIMIT 500），
          被当成"全集"用之后，库内超过 500 条时冷门 pattern 落在窗口外，
          整族修复会 attempted=0 静默空转——不报错、不留日志、不留审计。
        """
        pids = []
        for x in (ids or []):
            try:
                pids.append(int(x))
            except (TypeError, ValueError):
                continue
        if not pids:
            return []
        ph = ",".join("?" * len(pids))
        sql = "SELECT * FROM query_pattern WHERE id IN (%s)" % ph
        if not include_stale:
            sql += " AND stale=0"
        with self._lock, self._conn() as c:
            return [dict(r) for r in c.execute(sql, pids).fetchall()]

    def learning_start(self, sid, db, question, sql_text, category,
                       evidence, created_by):
        now = time.time()
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO knowledge_card (session_id, db_name, question,"
                " sql_text, category, evidence, status, rounds, created_by,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?, 'clarifying',0,?,?,?)",
                (sid, db, question, sql_text, category,
                 json.dumps(evidence, ensure_ascii=False), created_by, now, now))
            return cur.lastrowid

    def learning_get(self, card_id):
        with self._lock, self._conn() as c:
            r = c.execute("SELECT * FROM knowledge_card WHERE id=?",
                          (card_id,)).fetchone()
            return dict(r) if r else None

    def learning_open_by_session(self, sid):
        """该会话最新的未结卡（clarifying/pending/needs_human）。没有则 None。

        needs_human 也算"未结"：用户需要能对它说「取消」或补充口径重试，
        否则澄清失败后这张卡在对话里就彻底失联（2026-11-21 实测）。
        """
        with self._lock, self._conn() as c:
            r = c.execute(
                "SELECT * FROM knowledge_card WHERE session_id=? AND"
                " status IN ('clarifying','pending','needs_human')"
                " ORDER BY id DESC LIMIT 1",
                (sid,)).fetchone()
            return dict(r) if r else None

    def learning_update(self, card_id, **fields):
        fields = dict(fields)
        fields["updated_at"] = time.time()
        sets = ", ".join("%s=?" % k for k in fields)
        with self._lock, self._conn() as c:
            c.execute("UPDATE knowledge_card SET %s WHERE id=?" % sets,
                      list(fields.values()) + [card_id])

    def learning_pending(self, limit=50):
        """待处理卡：pending（可入库）+ needs_human（待人工补充口径）。

        needs_human 不进知识库（text 为空），但必须让审批人看得见、驳得掉，
        否则澄清失败的学习卡会永远沉底。
        """
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM knowledge_card WHERE status IN ('pending','needs_human')"
                " ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def learning_confirmed(self, limit=20):
        """已审批（confirmed）的知识卡，最新在前——「撤回知识卡」的数据源。

        与 pending 分开成两个接口而不是一个 status 参数：
        待审批和已入库是两种决策（批/驳 vs 撤回），前端版式和操作都不同；
        合在一起会让撤回按钮混进审批列表（2026-11-23 审查 C5 的教训：
        入口和权限必须一一对应）。
        """
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM knowledge_card WHERE status='confirmed'"
                " ORDER BY updated_at DESC LIMIT ?", (int(limit),)).fetchall()
            return [dict(r) for r in rows]

    def learning_stats(self, days=30):
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT status, COUNT(*) n FROM knowledge_card WHERE created_at>=?"
                " GROUP BY status", (since,)).fetchall()
            return {r["status"]: r["n"] for r in rows}

    def close(self):
        with self._lock:
            if self._conn_obj is not None:
                try:
                    self._conn_obj.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn_obj = None

    def _seed_users(self):
        """首次启动灌入默认角色。

        口令来自 auth.initial_password()：
        环境变量 / .env 配置 -> 用配置；没有配置 -> 随机生成并落盘。
        绝不使用固定的 `demo1234`（公开默认值 + boss 写权限 = 直接接管）。
        """
        from . import auth
        pwd, source = auth.initial_password(os.path.dirname(self.path))
        pwd_hash = auth.hash_password(pwd)
        users = [
            ("u_boss", "张总", "管理层", "boss"),
            ("u_analyst", "李分析", "数据分析部", "analyst"),
            ("u_cs", "王客服", "客服部", "cs"),
            ("u_ops", "赵运营", "运营部", "ops"),
        ]
        with self._lock, self._conn() as c:
            for uid, name, dept, role in users:
                c.execute(
                    "INSERT OR IGNORE INTO users (id,name,dept,role,password_hash,created_at) "
                    "VALUES (?,?,?,?,?,?)", (uid, name, dept, role, pwd_hash, time.time()))
                # 老库补列后 password_hash 为 NULL，这里一并补上
                c.execute(
                    "UPDATE users SET password_hash=? WHERE id=? "
                    "AND (password_hash IS NULL OR password_hash='')", (pwd_hash, uid))
        if source != "env":
            import sys
            if auth.is_weak_password(pwd):
                sys.stderr.write(
                    "\n[安全告警] 平台口令是弱口令 %r。请立刻在 .env 配置 "
                    "PLATFORM_DEFAULT_PASSWORD=<强口令> 并执行 "
                    "`python -m platform_app.server --reset-passwords`\n\n" % pwd)
            else:
                sys.stderr.write(
                    "[platform] 初始口令已生成：%s\n"
                    "           四个演示账号共用此口令；改口令：在 .env 配 "
                    "PLATFORM_DEFAULT_PASSWORD 后执行 "
                    "`python -m platform_app.server --reset-passwords`\n"
                    % os.path.join(os.path.dirname(self.path), "initial_password.txt"))

    # ---------- 会话 ----------
    def create_session(self, title="", user_id=None):
        sid = "s_" + str(int(time.time() * 1000)) + "_" + os.urandom(2).hex()
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO sessions (id,title,user_id,created_at,updated_at) "
                      "VALUES (?,?,?,?,?)", (sid, title or "新会话", user_id, now, now))
        return sid

    def list_sessions(self, limit=50, user_id=None):
        """user_id 非空时只列该用户的会话（数据隔离）。

        历史数据里标题可能是占位符（当时没有自动命名），展示时回退到首条
        用户消息，这样升级前后看到的标题口径一致，不用写迁移脚本刷库。
        """
        sql = ("SELECT s.id, s.title, s.created_at, s.updated_at, "
               "(SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS n, "
               "(SELECT substr(m.content,1,200) FROM messages m "
               " WHERE m.session_id=s.id AND m.role='user' ORDER BY m.id LIMIT 1) "
               "AS first_q "
               "FROM sessions s")
        args = []
        if user_id:
            sql += " WHERE s.user_id=?"
            args.append(user_id)
        sql += " ORDER BY s.updated_at DESC LIMIT ?"
        args.append(limit)
        with self._lock, self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            first_q = d.pop("first_q", None)
            if _is_placeholder_title(d.get("title")) and first_q:
                d["title"] = session_title_from_text(first_q)
            out.append(d)
        return out

    def rename_session(self, sid, title):
        with self._lock, self._conn() as c:
            c.execute("UPDATE sessions SET title=?, updated_at=? WHERE id=?",
                      (title, time.time(), sid))

    def delete_session(self, sid):
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM messages WHERE session_id=?", (sid,))
            c.execute("DELETE FROM turn_trace WHERE session_id=?", (sid,))
            c.execute("DELETE FROM sessions WHERE id=?", (sid,))

    def get_session(self, sid):
        with self._lock, self._conn() as c:
            r = c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        return dict(r) if r else None

    def session_owner(self, sid):
        """会话归属。返回 None 表示不存在或老数据（升级前没有 user_id）。"""
        if not sid:
            return None
        with self._lock, self._conn() as c:
            r = c.execute("SELECT user_id FROM sessions WHERE id=?", (sid,)).fetchone()
        return (r["user_id"] if r else None)

    # ---------- 消息 ----------
    def add_message(self, sid, role, content, meta=None):
        now = time.time()
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO messages (session_id,role,content,meta,created_at) VALUES (?,?,?,?,?)",
                (sid, role, content or "",
                 json.dumps(meta or {}, ensure_ascii=False), now))
            # 首条用户消息落库时顺手给会话起名：所有聊天入口（旧 Handler、
            # FastAPI demo/真实后端）都走这里，不需要每个入口各写一遍。
            # 条件 UPDATE 保证用户/代码显式指定的标题不会被覆盖。
            if role == "user":
                title = session_title_from_text(content)
                if title:
                    c.execute(_TITLE_GUARD_SQL, _title_guard_args(title, sid))
            c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, sid))
            return cur.lastrowid

    def get_message(self, sid, mid):
        """按 (会话, 消息id) 取单条消息，含解析后的 meta。

        为什么要 sid + mid 两个条件：只按 mid 取的话，任何人拿到一个 mid
        就能读到别的会话内容（mid 是自增整数，可枚举）。导出接口用它，
        归属校验由调用方做，这里保证"不会跨会话取到"。
        """
        try:
            mid_i = int(mid)
        except (TypeError, ValueError):
            return None
        with self._lock, self._conn() as c:
            r = c.execute(
                "SELECT * FROM messages WHERE id=? AND session_id=?",
                (mid_i, sid)).fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            d["meta"] = json.loads(d.get("meta") or "{}")
        except Exception:  # noqa: BLE001
            d["meta"] = {}
        return d

    def list_messages(self, sid, limit=200, recent=True):
        """读会话消息，按时间正序返回。

        recent=True（默认）取**最近** limit 条。2026-11-24 修：
        原实现是 `ORDER BY id LIMIT ?`，取的是**最早** limit 条——
        实测一个 46 条消息的会话，limit=20 拿到 id 477~496（会话开头），
        而用户正在问第 23 轮（id 522）。多轮上下文一直在用"会话开头"
        当"上文"，这是"聊两句就接不上"的头号原因。

        recent=False 取最早 limit 条；limit=None 取全量（导出用）。
        """
        with self._lock, self._conn() as c:
            if not limit:
                rows = c.execute(
                    "SELECT * FROM messages WHERE session_id=? ORDER BY id",
                    (sid,)).fetchall()
            elif recent:
                # 子查询倒序取最近 N 条，外层再正序，调用方拿到的仍是时间正序
                rows = c.execute(
                    "SELECT * FROM (SELECT * FROM messages WHERE session_id=? "
                    "ORDER BY id DESC LIMIT ?) ORDER BY id",
                    (sid, limit)).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM messages WHERE session_id=? ORDER BY id LIMIT ?",
                    (sid, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(d.get("meta") or "{}")
            except Exception:
                d["meta"] = {}
            out.append(d)
        return out

    def first_messages(self, sid, role="user", limit=5):
        """会话最前面的几条指定角色消息（会话锚点用）。

        为什么单独查：窗口只读最近 N 条，长会话里第一句根本不在其中，
        而它定义了整场对话的主题。这里不受 limit 影响。
        返回多条是为了跳过开头的寒暄（「你好」当主题会误导模型）。
        """
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM messages WHERE session_id=? AND role=? "
                "ORDER BY id LIMIT ?", (sid, role, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(d.get("meta") or "{}")
            except Exception:
                d["meta"] = {}
            out.append(d)
        return out

    # ---------- 轮次轨迹（会话记录） ----------
    _TRACE_FIELDS = (
        "turn_id", "session_id", "turn_seq", "trace_id", "user_id", "role",
        "status", "plugin", "action", "question", "llm_text", "decision",
        "params", "sql_text", "sql_source", "row_count", "error_code",
        "error_detail", "repair_attempts", "llm_hops", "model",
        "prompt_chars", "prompt_tokens", "completion_tokens", "total_tokens",
        "elapsed_ms", "history_hash", "answer", "created_at",
    )

    def add_turn_trace(self, trace):
        """写一条轮次轨迹；turn_seq 按 session 自增。返回 {id, turn_seq, turn_id}。"""
        t = dict(trace or {})
        now = time.time()
        t["created_at"] = float(t.get("created_at") or now)
        t.setdefault("turn_id", "tr_" + os.urandom(6).hex())
        t.setdefault("turn_seq", 0)
        t.setdefault("session_id", "")
        t.setdefault("status", "ok")
        with self._lock, self._conn() as c:
            try:
                row = c.execute(
                    "SELECT COALESCE(MAX(turn_seq), 0) + 1 AS n FROM turn_trace "
                    "WHERE session_id=?", (t["session_id"],)).fetchone()
                t["turn_seq"] = int((row["n"] if row else 1) or 1)
            except Exception:  # noqa: BLE001
                t["turn_seq"] = 1
            vals = [t.get(k) for k in self._TRACE_FIELDS]
            try:
                cur = c.execute(
                    "INSERT INTO turn_trace (%s) VALUES (%s)"
                    % (",".join(self._TRACE_FIELDS),
                       ",".join("?" * len(self._TRACE_FIELDS))), vals)
                return {"id": cur.lastrowid, "turn_seq": t["turn_seq"],
                        "turn_id": t["turn_id"]}
            except Exception:
                # 同一 turn_id 重试：返回已有行，不重复写
                r = c.execute("SELECT id,turn_seq,turn_id FROM turn_trace "
                              "WHERE turn_id=?", (t["turn_id"],)).fetchone()
                return dict(r) if r else None

    def list_turn_traces(self, sid, limit=5000):
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM turn_trace WHERE session_id=? "
                "ORDER BY turn_seq, id LIMIT ?", (sid, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def get_turn_trace(self, turn_id):
        with self._lock, self._conn() as c:
            r = c.execute("SELECT * FROM turn_trace WHERE turn_id=?",
                          (turn_id,)).fetchone()
        return dict(r) if r else None

    def stats_overview(self, days=7, limit=50000):
        """运营看板要的几个数，一次查完。

        为什么不做成 SQL 聚合：SQLite 没有 percentile，P50/P95 得在 Python 里算；
        而"看板"数据量是万级，拉回来算比装扩展省事得多。
        真要上十万级，再考虑预聚合表——现在不值得。

        返回里的 est_cost_cny 只有在配了 LLM_PRICE_IN/OUT 时才有值（元/百万 token），
        没配就返回 None，绝不编一个"0 元"出来误导人。
        """
        since = time.time() - max(1, int(days)) * 86400
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT sql_source, status, plugin, role, llm_hops, elapsed_ms,"
                " prompt_tokens, completion_tokens, total_tokens, created_at"
                " FROM turn_trace WHERE created_at>=?"
                " ORDER BY created_at DESC LIMIT ?",
                (since, int(limit))).fetchall()
        data = [dict(r) for r in rows]
        n = len(data)

        def _pct(vals, p):
            if not vals:
                return 0
            vals = sorted(vals)
            idx = min(len(vals) - 1, max(0, int(round(len(vals) * p)) - 1))
            return int(vals[idx])

        def _count(key, default="?"):
            out = {}
            for r in data:
                k = (r.get(key) or default) or default
                out[k] = out.get(k, 0) + 1
            return dict(sorted(out.items(), key=lambda kv: -kv[1]))

        lat = [int(r.get("elapsed_ms") or 0) for r in data]
        pt = sum(int(r.get("prompt_tokens") or 0) for r in data)
        ct = sum(int(r.get("completion_tokens") or 0) for r in data)
        tt = sum(int(r.get("total_tokens") or 0) for r in data)

        price_in = _env_float("LLM_PRICE_IN")     # 元 / 百万 prompt token
        price_out = _env_float("LLM_PRICE_OUT")   # 元 / 百万 completion token
        cost = None
        if price_in is not None or price_out is not None:
            cost = round((pt / 1e6) * (price_in or 0)
                         + (ct / 1e6) * (price_out or 0), 4)

        return {
            "days": int(days),
            "turns": n,
            "by_path": _count("sql_source", default="(未标注)"),
            "by_status": _count("status"),
            "by_plugin": _count("plugin", default="(无)"),
            "by_role": _count("role", default="(匿名)"),
            "llm_hops": {
                "0": sum(1 for r in data if int(r.get("llm_hops") or 0) == 0),
                "1": sum(1 for r in data if int(r.get("llm_hops") or 0) == 1),
                "2+": sum(1 for r in data if int(r.get("llm_hops") or 0) >= 2),
            },
            "percentiles_ms": {"p50": _pct(lat, 0.50),
                               "p95": _pct(lat, 0.95),
                               "p99": _pct(lat, 0.99),
                               "avg": int(sum(lat) / n) if n else 0},
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": tt,
            "est_cost_cny": cost,
            "price_configured": cost is not None,
        }

    def prune_turn_traces(self, keep_days=90):
        """清理过期热轨迹；JSONL 冷存档由 transcript.prune_archives 管。"""
        try:
            keep = int(os.environ.get("PLATFORM_TRANSCRIPT_KEEP_DAYS") or keep_days)
        except (TypeError, ValueError):
            keep = keep_days
        if keep <= 0:
            return 0
        cutoff = time.time() - keep * 86400
        with self._lock, self._conn() as c:
            cur = c.execute("DELETE FROM turn_trace WHERE created_at<?", (cutoff,))
            return cur.rowcount or 0

    # ---------- 审计 ----------
    def add_audit(self, sid, plugin, action, params, ok, detail="", elapsed_ms=0,
                  operator=None, user=None, error_code=""):
        """写审计。

        operator 是"谁干的"——确认写操作时必须有，否则审计只能证明
        "有人确认了"，证明不了是谁（审计 P2 #20）。

        user（2026-11-21 平台审查 S-05）：会话用户信息，补齐 audit 表
        user_id / dept / role 三列。以前这三列 schema 加了但从不写，
        332 行审计"操作人"100% 为空，事后无法追责。登录失败等没有
        会话的事件也要传 {"id": 尝试的账号}，至少能归因到账号。
        """
        p = dict(params or {}) if isinstance(params, dict) else {"value": params}
        if operator:
            p["_operator"] = operator
        u = user or {}
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO audit (session_id,plugin,action,params,ok,detail,"
                "elapsed_ms,created_at,user_id,dept,role,error_code) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, plugin, action, json.dumps(p, ensure_ascii=False),
                 1 if ok else 0, (detail or "")[:2000], int(elapsed_ms or 0),
                 time.time(), u.get("id"), u.get("dept"), u.get("role"),
                 error_code or ""))

    def prune_audit(self, keep_days=180):
        """审计表只增不删会拖慢查询，启动时按保留期清一次。

        保留期用环境变量 AUDIT_KEEP_DAYS 覆盖（0 表示永不清理）。
        """
        try:
            keep = int(os.environ.get("AUDIT_KEEP_DAYS") or keep_days)
        except (TypeError, ValueError):
            keep = keep_days
        if keep <= 0:
            return 0
        cutoff = time.time() - keep * 86400
        n = 0
        with self._lock, self._conn() as c:
            for table, col in (("audit", "created_at"), ("usage_log", "created_at"),
                               ("cache_event", "created_at"), ("harvest_log", "created_at")):
                try:
                    cur = c.execute("DELETE FROM %s WHERE %s < ?" % (table, col),
                                    (cutoff,))
                    n += cur.rowcount or 0
                except Exception:  # noqa: BLE001
                    pass
        return n


    def list_audit(self, limit=100, viewer_user=None):
        """审计流水。

        viewer_user 非空时只返回「自己会话」的审计行（非 boss 视角），
        防止运营/分析读到老板和其他人的问题原文与 SQL（平台审查 S-06）。
        boss/内部调用传 None 看全量。
        """
        with self._lock, self._conn() as c:
            if viewer_user:
                rows = c.execute(
                    "SELECT * FROM audit WHERE session_id IN "
                    "(SELECT id FROM sessions WHERE user_id=?) "
                    "ORDER BY id DESC LIMIT ?",
                    ((viewer_user or {}).get("id"), limit)).fetchall()
            else:
                rows = c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?",
                                 (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---------- 待确认写操作（confirm_task） ----------
    # 这一组方法的共同原则：**状态迁移必须带旧状态条件**。
    # "先 SELECT 判断是不是 PENDING，再 UPDATE" 会在并发下双执行：
    # 两个请求同时读到 PENDING，都通过判断，都执行一次写操作。
    # 所以一次性写成 UPDATE ... WHERE status='PENDING'，用 rowcount==1 当抢到锁。
    def put_confirm(self, task):
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO confirm_task"
                " (id,session_id,plugin,question,params,preview,operator,status,"
                "  created_at,expires_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (task["id"], task.get("session_id"), task["plugin"],
                 task.get("question") or "",
                 json.dumps(task.get("params") or {}, ensure_ascii=False),
                 (json.dumps(task.get("preview"), ensure_ascii=False)
                  if task.get("preview") is not None else None),
                 task.get("operator"), task.get("status") or "PENDING",
                 task["created_at"], task["expires_at"]))

    def get_confirm(self, pid):
        with self._lock, self._conn() as c:
            r = c.execute("SELECT * FROM confirm_task WHERE id=?", (pid,)).fetchone()
        return _confirm_row(r)

    def claim_confirm(self, pid, by=None):
        """PENDING -> EXECUTING。返回 (task, "") 或 (None, 原因)。

        原因取值：NOT_FOUND / EXPIRED / ALREADY_<状态>。
        调用方据此给出"已过期""已被处理"这类准确提示，
        而不是笼统的"不存在或已过期"（审计里分不清是哪种）。
        """
        now = time.time()
        with self._lock, self._conn() as c:
            cur = c.execute(
                "UPDATE confirm_task SET status='EXECUTING', started_at=?, confirmed_by=?"
                " WHERE id=? AND status='PENDING' AND expires_at>?",
                (now, by, pid, now))
            if cur.rowcount == 1:
                r = c.execute("SELECT * FROM confirm_task WHERE id=?", (pid,)).fetchone()
                return _confirm_row(r), ""
            r = c.execute("SELECT * FROM confirm_task WHERE id=?", (pid,)).fetchone()
            if r is None:
                return None, "NOT_FOUND"
            if r["status"] == "PENDING" and (r["expires_at"] or 0) <= now:
                c.execute("UPDATE confirm_task SET status='EXPIRED', finished_at=?"
                          " WHERE id=? AND status='PENDING'", (now, pid))
                return None, "EXPIRED"
            return None, "ALREADY_" + str(r["status"])

    def cancel_confirm(self, pid, by=None):
        """PENDING -> CANCELLED。返回 (task, "") 或 (None, 原因)。"""
        now = time.time()
        with self._lock, self._conn() as c:
            cur = c.execute(
                "UPDATE confirm_task SET status='CANCELLED', finished_at=?, confirmed_by=?"
                " WHERE id=? AND status='PENDING'", (now, by, pid))
            if cur.rowcount != 1:
                r = c.execute("SELECT status FROM confirm_task WHERE id=?",
                              (pid,)).fetchone()
                return None, ("NOT_FOUND" if r is None
                              else "ALREADY_" + str(r["status"]))
            r = c.execute("SELECT * FROM confirm_task WHERE id=?", (pid,)).fetchone()
            return _confirm_row(r), ""

    def finish_confirm(self, pid, ok, detail=""):
        """EXECUTING -> SUCCEEDED / FAILED。失败也要落状态，否则永远卡在 EXECUTING。"""
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE confirm_task SET status=?, finished_at=?, result=?"
                " WHERE id=? AND status='EXECUTING'",
                ("SUCCEEDED" if ok else "FAILED", now, str(detail or "")[:1000], pid))

    def list_confirm(self, sid=None, status="PENDING", live_only=True, limit=100):
        q = "SELECT * FROM confirm_task WHERE status=?"
        args = [status]
        if sid:
            q += " AND session_id=?"
            args.append(sid)
        if live_only:
            q += " AND expires_at>?"
            args.append(time.time())
        q += " ORDER BY created_at ASC LIMIT ?"
        args.append(int(limit))
        with self._lock, self._conn() as c:
            rows = c.execute(q, tuple(args)).fetchall()
        return [_confirm_row(r) for r in rows]

    def expire_confirm(self, now=None):
        """把所有过期的 PENDING 标成 EXPIRED。返回处理条数。"""
        now = now or time.time()
        with self._lock, self._conn() as c:
            cur = c.execute(
                "UPDATE confirm_task SET status='EXPIRED', finished_at=?"
                " WHERE status='PENDING' AND expires_at<=?", (now, now))
            return cur.rowcount or 0

    def prune_confirm(self, keep_days=7):
        """已结束的确认任务只留一段时间。PENDING 永不清理——那是活数据。"""
        try:
            keep = int(os.environ.get("CONFIRM_KEEP_DAYS") or keep_days)
        except (TypeError, ValueError):
            keep = keep_days
        if keep <= 0:
            return 0
        cutoff = time.time() - keep * 86400
        with self._lock, self._conn() as c:
            cur = c.execute(
                "DELETE FROM confirm_task WHERE status<>'PENDING' AND created_at<?",
                (cutoff,))
            return cur.rowcount or 0

    # ---------- 用户 / 角色 ----------
    def list_users(self):
        """只返回展示用字段。**不含 password_hash**，避免顺手序列化出去。"""
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT id,name,dept,role FROM users ORDER BY role").fetchall()
        return [dict(r) for r in rows]

    def get_user(self, uid):
        with self._lock, self._conn() as c:
            r = c.execute(
                "SELECT id,name,dept,role FROM users WHERE id=?", (uid,)).fetchone()
        return dict(r) if r else None

    def set_password(self, uid, password):
        """给单个账号设置新口令（用户自助改密用）。返回是否更新到行。"""
        from . import auth
        pwd = (password or "").strip()
        if not pwd:
            raise ValueError("口令不能为空")
        h = auth.hash_password(pwd)
        with self._lock, self._conn() as c:
            cur = c.execute("UPDATE users SET password_hash=? WHERE id=?", (h, uid))
            return (cur.rowcount or 0) > 0

    def reset_passwords(self):
        """把所有账号口令重置为配置里的 PLATFORM_DEFAULT_PASSWORD。

        为什么需要这个入口：默认口令不再是公开的 demo1234，改成"环境变量或
        随机生成"。已经跑起来的库，光改 .env 不会影响现有哈希，必须有个
        显式的重置动作。运维语义清晰：改配置 -> 执行一次 -> 生效。
        返回重置的账号数（不回传口令，避免它出现在日志/终端里）。
        """
        from . import auth
        pwd = auth.default_password()
        if not pwd:
            raise RuntimeError(
                "没有配置 PLATFORM_DEFAULT_PASSWORD（环境变量或 agent-plugins/.env），"
                "拒绝把口令重置成随机值——那会让所有人都登不上。")
        h = auth.hash_password(pwd)
        with self._lock, self._conn() as c:
            cur = c.execute("UPDATE users SET password_hash=?", (h,))
            n = cur.rowcount or 0
        return n

    def configured_password_matches(self, uid="u_boss"):
        """配置里的 PLATFORM_DEFAULT_PASSWORD 是否还能登录（启动自检）。

        _seed_users 对已存在用户是 INSERT OR IGNORE：改 .env 不会更新旧哈希。
        没有这个检查，表现是「服务起来了，但所有账号都 401」，很难第一眼定位。
        """
        from . import auth
        pwd = auth.default_password()
        if not pwd:
            return False
        return self.verify_login(uid, pwd) is not None

    # ---------- 登录与会话 ----------
    def verify_login(self, uid, password):
        """口令正确返回用户（不含哈希），否则 None。"""
        from . import auth
        with self._lock, self._conn() as c:
            r = c.execute(
                "SELECT id,name,dept,role,password_hash FROM users WHERE id=?",
                (uid,)).fetchone()
        if not r or not r["password_hash"]:
            return None
        if not auth.verify_password(password, r["password_hash"]):
            return None
        u = dict(r)
        u.pop("password_hash", None)
        return u

    def create_web_session(self, uid, ttl=None):
        from . import auth
        ttl = ttl or auth.SESSION_TTL
        token = auth.new_token()
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO web_session (token,user_id,created_at,last_seen,expires_at)"
                " VALUES (?,?,?,?,?)", (token, uid, now, now, now + ttl))
            c.execute("DELETE FROM web_session WHERE expires_at<?", (now,))
        return token

    def get_web_session(self, token):
        """token 有效返回用户；过期/不存在返回 None。

        last_seen 不再每个请求都写：一个页面 5~6 个接口就是 5~6 次写事务，
        在 SQLite 单写者下会把并发上限压死（审计 P1 #10）。
        改成「距上次更新超过 5 分钟才写」，够用且几乎不再产生写事务。
        """
        if not token:
            return None
        now = time.time()
        with self._lock, self._conn() as c:
            r = c.execute(
                "SELECT user_id,expires_at,last_seen FROM web_session WHERE token=?",
                (token,)).fetchone()
            if not r or float(r["expires_at"]) < now:
                return None
            try:
                stale = (now - float(r["last_seen"] or 0)) > 300
            except (TypeError, ValueError):
                stale = True
            if stale:
                c.execute("UPDATE web_session SET last_seen=? WHERE token=?", (now, token))
            u = c.execute(
                "SELECT id,name,dept,role FROM users WHERE id=?", (r["user_id"],)).fetchone()
        return dict(u) if u else None

    def delete_web_session(self, token):
        if not token:
            return
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM web_session WHERE token=?", (token,))

    def delete_user_web_sessions(self, uid):
        """撤销某账号的全部会话（改密后调用，平台审查 S-08）。

        以前登出只删当前 token、改密也不失效旧会话：会话被劫持后
        改密+登出都踢不掉攻击者。改密是"怀疑泄露"的标准动作，必须全撤。
        """
        if not uid:
            return 0
        with self._lock, self._conn() as c:
            cur = c.execute("DELETE FROM web_session WHERE user_id=?", (uid,))
            return cur.rowcount or 0

    # ---------- 使用日志 ----------
    def log_usage(self, user, session_id, plugin, intent, question, ok,
                  error_code="", elapsed_ms=0, llm_hops=0, prompt_chars=0):
        user = user or {}
        # 归一化在这里算好落库：频次统计（缓存准入阈值 / 沉淀候选）只查
        # q_norm 不再各自归一——一份计数两个消费者，避免口径漂移。
        try:
            from platform_app.qcache import normalize_syn
            q_norm = normalize_syn(question or "") if question else ""
        except Exception:  # noqa: BLE001  归一化失败不挡记账
            q_norm = ""
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO usage_log (user_id,dept,role,session_id,plugin,intent,"
                " question,q_norm,ok,error_code,elapsed_ms,llm_hops,prompt_chars,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (user.get("id"), user.get("dept"), user.get("role"), session_id,
                 plugin or "-", intent or "", (question or "")[:500], q_norm[:300],
                 1 if ok else 0, error_code or "", int(elapsed_ms or 0),
                 int(llm_hops or 0), int(prompt_chars or 0), time.time()))

    def usage_summary(self, days=30):
        """总览：调用次数、成功率、平均耗时、按插件/部门/角色分布。"""
        since = time.time() - days * 86400
        out = {}
        with self._lock, self._conn() as c:
            out["total"] = c.execute(
                "SELECT COUNT(*) FROM usage_log WHERE created_at>=?", (since,)).fetchone()[0]
            out["ok"] = c.execute(
                "SELECT COUNT(*) FROM usage_log WHERE created_at>=? AND ok=1",
                (since,)).fetchone()[0]
            row = c.execute(
                "SELECT AVG(elapsed_ms), AVG(llm_hops), AVG(prompt_chars) "
                "FROM usage_log WHERE created_at>=?", (since,)).fetchone()
            out["avg_ms"] = int(row[0] or 0)
            out["avg_hops"] = round(row[1] or 0, 1)
            out["avg_prompt"] = int(row[2] or 0)
            out["by_plugin"] = [dict(r) for r in c.execute(
                "SELECT plugin, COUNT(*) n, SUM(ok) ok, AVG(elapsed_ms) avg_ms "
                "FROM usage_log WHERE created_at>=? GROUP BY plugin ORDER BY n DESC",
                (since,)).fetchall()]
            out["by_dept"] = [dict(r) for r in c.execute(
                "SELECT COALESCE(dept,'未标注') dept, COUNT(*) n, SUM(ok) ok "
                "FROM usage_log WHERE created_at>=? GROUP BY dept ORDER BY n DESC",
                (since,)).fetchall()]
            out["by_role"] = [dict(r) for r in c.execute(
                "SELECT COALESCE(role,'未标注') role, COUNT(*) n FROM usage_log "
                "WHERE created_at>=? GROUP BY role ORDER BY n DESC", (since,)).fetchall()]
        out["days"] = days
        out["success_rate"] = round(out["ok"] * 100.0 / out["total"], 1) if out["total"] else 0
        return out

    def top_questions(self, days=30, limit=15):
        """高频问题：同一问题被问了多少次、成功几次、平均多久。

        用途不是"看看热闹"，而是找可以沉淀成固化查询的候选项。
        注意：这里按**原文**分组，只适合人看报表；机器消费（缓存准入
        阈值 / 沉淀候选）请用 question_top_norm / question_ask_count——
        按原文分组时换个问法频次就断了，阈值永远到不了。
        """
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT question, COUNT(*) n, SUM(ok) ok, AVG(elapsed_ms) avg_ms, "
                "       MAX(created_at) last_at, MIN(plugin) plugin "
                "FROM usage_log WHERE created_at>=? AND question<>'' "
                "GROUP BY question ORDER BY n DESC, last_at DESC LIMIT ?",
                (since, limit)).fetchall()
        return [dict(r) for r in rows]

    def question_ask_count(self, q_norm, days=30):
        """某个归一化问句在窗口内被**成功**问了几次（缓存准入阈值用）。

        只数 ok=1：失败的提问不是"复用"，不该把一条没验证过的 SQL
        顶进缓存。调用方（log_usage 已记账，含当前这次）。
        """
        if not q_norm:
            return 0
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT COUNT(*) FROM usage_log"
                " WHERE q_norm=? AND ok=1 AND created_at>=?",
                (q_norm, since)).fetchone()
            return int(row[0] or 0) if row else 0

    def question_top_norm(self, days=30, limit=50):
        """按归一化问句聚合的高频问题（沉淀候选用）。

        与 question_ask_count 共用 usage_log.q_norm——准入阈值（3 次）
        和候选露出（2 次）是同一条计数管线上的两个门槛，不是两套统计。
        sample_question 取该组最近一次的原话，纯给人看。
        """
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT q_norm, COUNT(*) n, SUM(ok) ok, AVG(elapsed_ms) avg_ms, "
                "       MAX(created_at) last_at, "
                "       (SELECT question FROM usage_log u2"
                "         WHERE u2.q_norm=u.q_norm"
                "         ORDER BY created_at DESC LIMIT 1) sample_question "
                "FROM usage_log u"
                " WHERE created_at>=? AND q_norm<>'' "
                " GROUP BY q_norm ORDER BY n DESC, last_at DESC LIMIT ?",
                (since, limit)).fetchall()
        return [dict(r) for r in rows]

    def failure_breakdown(self, days=30):
        """失败原因归类：直接指向该改哪里。"""
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT error_code, plugin, COUNT(*) n FROM usage_log "
                "WHERE created_at>=? AND ok=0 GROUP BY error_code, plugin ORDER BY n DESC",
                (since,)).fetchall()
        return [dict(r) for r in rows]

    def intent_hotspots(self, days=30, limit=12):
        """意图热点：按关键词看大家在问什么类型的问题。"""
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT intent, COUNT(*) n, SUM(ok) ok FROM usage_log "
                "WHERE created_at>=? AND intent<>'' GROUP BY intent ORDER BY n DESC LIMIT ?",
                (since, limit)).fetchall()
        return [dict(r) for r in rows]

    def write_audit(self, days=60, limit=200):
        """写操作审计：谁、什么时候、改了什么、成没成功。"""
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM audit WHERE created_at>=? AND action LIKE 'write%' "
                "ORDER BY id DESC LIMIT ?", (since, limit)).fetchall()
        return [dict(r) for r in rows]

    # ---------- 沉淀查询 ----------
    def add_saved_query(self, title, db, sql_text, question, created_by):
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO saved_query (title,db,sql_text,question,created_by,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (title, db, sql_text, question, created_by, time.time()))
            return cur.lastrowid

    def list_saved_queries(self, limit=100):
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT * FROM saved_query ORDER BY id DESC LIMIT ?",
                             (limit,)).fetchall()
        return [dict(r) for r in rows]

    def delete_saved_query(self, qid):
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM saved_query WHERE id=?", (qid,))
    # ---------- 查询知识库 ----------
    def add_query_pattern(self, question, question_norm, db, sql_text,
                          tables, plugin, verified, creator, sql_fp="",
                          data_version="", scope="", tables_fp=""):
        """写入沉淀。同一 (question_norm, db, scope) 已存在时**更新**而不是丢弃。

        为什么必须更新：重新导入数据后 catalog 版本变了，旧模式的 SQL 可能
        引用已删除的列。只跳过会让缓存永远停在旧版本；更新则让它跟着数据走。

        为什么唯一键要带 scope：不带 scope 时同问题不同角色会互相覆盖，
        加行级权限后就是越权（审计 P1 #11）。
        """
        with self._lock, self._conn() as c:
            try:
                cur = c.execute(
                    "INSERT INTO query_pattern (question,question_norm,db,sql_text,"
                    " tables,plugin,verified,creator,created_at,last_used,sql_fp,"
                    " data_version,scope,tables_fp)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (question, question_norm, db, sql_text,
                     json.dumps(tables or [], ensure_ascii=False),
                     plugin, 1 if verified else 0, creator, time.time(),
                     time.time(), sql_fp, data_version, scope or "", tables_fp))
                return cur.lastrowid
            except sqlite3.IntegrityError:
                row = c.execute(
                    "SELECT id,data_version,scope,sql_fp FROM query_pattern "
                    "WHERE question_norm=? AND db=? AND COALESCE(scope,'')=?",
                    (question_norm, db, scope or "")).fetchone()
                if not row:
                    return None
                # 完全没变：算重复，返回 None（监控里记为 duplicate，不刷"成功"）
                if ((row["data_version"] or "") == (data_version or "")
                        and (row["sql_fp"] or "") == (sql_fp or "")):
                    return None
                c.execute(
                    "UPDATE query_pattern SET question=?,sql_text=?,tables=?,plugin=?,"
                    " verified=?,creator=?,last_used=?,sql_fp=?,data_version=?,scope=?,"
                    " tables_fp=?,stale=0 WHERE id=?",
                    (question, sql_text, json.dumps(tables or [], ensure_ascii=False),
                     plugin, 1 if verified else 0, creator, time.time(), sql_fp,
                     data_version, scope or "", tables_fp, row["id"]))
                return row["id"]

    def list_query_patterns(self, db=None, include_stale=False, limit=500,
                            scope=None):
        sql = "SELECT * FROM query_pattern WHERE 1=1"
        args = []
        if db:
            sql += " AND db=?"
            args.append(db)
        if not include_stale:
            sql += " AND stale=0"
        if scope is not None:
            sql += " AND scope=?"
            args.append(scope)
        sql += " ORDER BY hit_count DESC, id DESC LIMIT ?"
        args.append(limit)
        with self._lock, self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def get_pattern_by_norm(self, norm, db, scope=None):
        """按归一问题取模式。scope 给定时只认同角色（唯一键含 scope）。

        scope=None 表示"不限角色"（旧调用方式），此时可能取到任意角色的一行——
        只在展示/排查用，缓存命中路径必须传 scope。
        """
        with self._lock, self._conn() as c:
            if scope is None:
                r = c.execute(
                    "SELECT * FROM query_pattern WHERE question_norm=? AND db=? "
                    "ORDER BY id DESC LIMIT 1", (norm, db)).fetchone()
            else:
                r = c.execute(
                    "SELECT * FROM query_pattern WHERE question_norm=? AND db=? "
                    "AND COALESCE(scope,'')=? ORDER BY id DESC LIMIT 1",
                    (norm, db, scope or "")).fetchone()
        return dict(r) if r else None

    def find_sql_for_question(self, question_norm, db=None):
        """从沉淀里找回某个问题的 SQL（供「一键沉淀」用）。

        为什么改：以前 `_find_sql_for_question` 去 audit 里翻，可 audit 只存了
        question、没存 SQL，函数因此恒返回 None，整个功能是死的（审计 P1 #8）。

        数据源按可靠度：
          1. query_pattern（已经有 SQL，最直接）
          2. harvest_log -> pattern_id -> query_pattern（自动采集时的落点）
        """
        with self._lock, self._conn() as c:
            if db:
                r = c.execute(
                    "SELECT sql_text,db FROM query_pattern WHERE question_norm=? AND db=? "
                    "AND stale=0 ORDER BY success_count DESC, id DESC LIMIT 1",
                    (question_norm, db)).fetchone()
            else:
                r = c.execute(
                    "SELECT sql_text,db FROM query_pattern WHERE question_norm=? "
                    "AND stale=0 ORDER BY success_count DESC, id DESC LIMIT 1",
                    (question_norm,)).fetchone()
            if r and r["sql_text"]:
                return r["sql_text"], r["db"]
            r = c.execute(
                "SELECT q.sql_text, q.db FROM harvest_log h "
                "JOIN query_pattern q ON q.id=h.pattern_id "
                "WHERE h.question=? AND h.pattern_id IS NOT NULL "
                "AND q.stale=0 ORDER BY h.id DESC LIMIT 1", (question_norm,)).fetchone()
        if r and r["sql_text"]:
            return r["sql_text"], r["db"]
        return None, None

    def bump_pattern(self, pid, ok):
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE query_pattern SET hit_count=hit_count+1, "
                "success_count=success_count+?, fail_count=fail_count+?, "
                "last_used=? WHERE id=?",
                (1 if ok else 0, 0 if ok else 1, time.time(), pid))

    def mark_pattern_stale(self, pid):
        with self._lock, self._conn() as c:
            c.execute("UPDATE query_pattern SET stale=1 WHERE id=?", (pid,))

    def verify_pattern(self, pid, verified=1):
        with self._lock, self._conn() as c:
            c.execute("UPDATE query_pattern SET verified=? WHERE id=?",
                      (1 if verified else 0, pid))

    # ---------------- 知识沉淀变更日志（回溯 / 回退） ----------------
    def get_pattern_snapshot(self, pid):
        """取一条 pattern 的改前快照。没有则 None。"""
        with self._lock, self._conn() as c:
            r = c.execute(
                "SELECT id, sql_text, sql_fp, verified, stale, version, updated_at"
                " FROM query_pattern WHERE id=?", (pid,)).fetchone()
            return dict(r) if r else None

    def log_pattern_change(self, batch_id, card_id, pid, action, actor,
                           before=None, after=None, ok=True, detail=""):
        """记一条变更。before/after 各是 {sql_text,sql_fp,verified,stale}。"""
        def _g(d, k, default=""):
            return (d or {}).get(k, default)
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO pattern_change_log (batch_id,card_id,pattern_id,action,"
                "actor,before_sql,before_fp,before_verified,before_stale,after_sql,"
                "after_fp,after_verified,after_stale,ok,detail,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (batch_id, card_id or 0, pid, action, actor or "",
                 _g(before, "sql_text"), _g(before, "sql_fp"),
                 1 if _g(before, "verified", 0) else 0,
                 1 if _g(before, "stale", 0) else 0,
                 _g(after, "sql_text"), _g(after, "sql_fp"),
                 1 if _g(after, "verified", 0) else 0,
                 1 if _g(after, "stale", 0) else 0,
                 1 if ok else 0, (detail or "")[:500], time.time()))
            return cur.lastrowid

    def list_pattern_changes(self, batch_id=None, card_id=None, pid=None,
                             limit=100):
        """按 batch/卡/pattern 查变更流水（默认全查，最新的在前）。

        排序用自增 id 而不是 created_at：同一批写入会拿到相同的时间戳
        （实测 audit 表 608 行只有 585 个不同 created_at），
        用时间排序在"同批两条谁先谁后"上是不可靠的。
        """
        where, args = [], []
        if batch_id:
            where.append("batch_id=?"); args.append(batch_id)
        if card_id:
            where.append("card_id=?"); args.append(card_id)
        if pid:
            where.append("pattern_id=?"); args.append(pid)
        sql = "SELECT * FROM pattern_change_log"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._lock, self._conn() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def restore_pattern(self, pid, before):
        """低层写：把一条 pattern 原样写回 before 快照。

        ⚠️ 已不是回退入口（2026-11-23 审查 P0-1/P1-2）：
        它不校验版本、不打回退印记、不写回退流水——直接调它等于"盲退"。
        业务回退统一走 `revert_pattern_change`。保留本方法只为
        迁移脚本与单测构造状态。
        """
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE query_pattern SET sql_text=?, sql_fp=?, verified=?, stale=?,"
                " version=version+1, updated_at=? WHERE id=?",
                (before.get("sql_text") or "", before.get("sql_fp") or "",
                 1 if before.get("verified") else 0,
                 1 if before.get("stale") else 0, time.time(), pid))

    def delete_pattern(self, pid):
        with self._lock, self._conn() as c:
            cur = c.execute("DELETE FROM query_pattern WHERE id=?", (pid,))
            return cur.rowcount or 0

    def delete_patterns(self, pids):
        """批量硬删除 pattern 行（审批后清理没转正的 stale 族员用）。

        id 是 AUTOINCREMENT，删除后不复用：pattern_change_log 里的
        pattern_id 引用不会错位到新行；流水行自带 before/after 快照，
        自足可读，不依赖原行存在。
        """
        ids = []
        for x in (pids or []):
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                continue
        if not ids:
            return 0
        ph = ",".join("?" * len(ids))
        with self._lock, self._conn() as c:
            cur = c.execute(
                "DELETE FROM query_pattern WHERE id IN (%s)" % ph, ids)
            return cur.rowcount or 0

    def prune_stale_patterns(self, keep_days=90):
        """清理「注定不会再转正」的 stale 残留（2026-11-23 拍板的策略）。

        没转正的 stale 行（审批没修成的族员、被驳回的卡的族员）只剩
        死重：慢路径已有向量库规则卡兜底，它们不会服务任何缓存命中，
        却会一直占着表和族扫描。到龄即删。

        保护两类：
          - 待审批卡（pending/needs_human）evidence.suppressed 引用的行：
            审批时整族修复还要按 id 取它们，删了主链路就断；
          - 非 stale 行一律不动。
        created_at 是"首次采集"时间，可能远早于变 stale 的时间——没关系：
        只要卡还在待审批，行就被 protect 挡住；卡一旦确认/驳回，
        没转正的行就是死重，到龄即清。
        """
        try:
            keep = int(os.environ.get("PLATFORM_STALE_KEEP_DAYS") or keep_days)
        except (TypeError, ValueError):
            keep = keep_days
        if keep <= 0:
            return 0
        cutoff = time.time() - keep * 86400
        protect = set()
        try:
            for card in self.learning_pending(limit=500):
                ev = card.get("evidence")
                if not ev:
                    continue
                try:
                    data = json.loads(ev) if isinstance(ev, str) else ev
                except ValueError:
                    continue
                for x in (data or {}).get("suppressed") or []:
                    try:
                        protect.add(int(x))
                    except (TypeError, ValueError):
                        continue
        except Exception:  # noqa: BLE001  保护名单取不到时宁可不删
            protect = set()
            return 0
        with self._lock, self._conn() as c:
            if protect:
                ph = ",".join("?" * len(protect))
                cur = c.execute(
                    "DELETE FROM query_pattern WHERE stale=1 AND created_at<?"
                    " AND id NOT IN (%s)" % ph, [cutoff] + sorted(protect))
            else:
                cur = c.execute(
                    "DELETE FROM query_pattern WHERE stale=1 AND created_at<?",
                    (cutoff,))
            return cur.rowcount or 0

    def get_pattern(self, pid):
        with self._lock, self._conn() as c:
            r = c.execute(
                "SELECT id,question,db,sql_text,scope,creator,verified "
                "FROM query_pattern WHERE id=?", (pid,)).fetchone()
        return dict(r) if r else None

    # ---------- 缓存流水 ----------
    def add_cache_event(self, user_id, pattern_id, question, matched_by, ok, saved_ms):
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO cache_event (user_id,pattern_id,question,matched_by,ok,"
                " saved_ms,created_at) VALUES (?,?,?,?,?,?,?)",
                (user_id, pattern_id, (question or "")[:300], matched_by,
                 1 if ok else 0, int(saved_ms or 0), time.time()))

    def cache_stats(self, days=30):
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            hits = c.execute(
                "SELECT COUNT(*) FROM cache_event WHERE created_at>=?", (since,)).fetchone()[0]
            saved = c.execute(
                "SELECT COALESCE(SUM(saved_ms),0) FROM cache_event WHERE created_at>=? "
                "AND ok=1", (since,)).fetchone()[0]
            okn = c.execute(
                "SELECT COUNT(*) FROM cache_event WHERE created_at>=? AND ok=1",
                (since,)).fetchone()[0]
            pats = c.execute("SELECT COUNT(*) FROM query_pattern").fetchone()[0]
            stales = c.execute(
                "SELECT COUNT(*) FROM query_pattern WHERE stale=1").fetchone()[0]
            by = c.execute(
                "SELECT matched_by, COUNT(*) n FROM cache_event WHERE created_at>=? "
                "GROUP BY matched_by ORDER BY n DESC", (since,)).fetchall()
        return {"hits": hits, "ok_hits": okn, "saved_ms": int(saved or 0),
                "patterns": pats, "stale": stales, "days": days,
                "by_match": [dict(r) for r in by],
                "hit_rate_note": "命中即跳过 LLM 决策+选表+生成"}

    def top_patterns(self, limit=20, scope=None):
        """高频沉淀。scope 给定时只返回该角色的沉淀（平台审查 S-06）。"""
        with self._lock, self._conn() as c:
            if scope:
                rows = c.execute(
                    "SELECT id,question,db,sql_text,tables,hit_count,success_count,"
                    " fail_count,verified,stale,last_used,sql_fp FROM query_pattern "
                    "WHERE scope=? ORDER BY hit_count DESC, success_count DESC LIMIT ?",
                    (scope, limit)).fetchall()
            else:
                rows = c.execute(
                    "SELECT id,question,db,sql_text,tables,hit_count,success_count,"
                    " fail_count,verified,stale,last_used,sql_fp FROM query_pattern "
                    "ORDER BY hit_count DESC, success_count DESC LIMIT ?",
                    (limit,)).fetchall()
        return [dict(r) for r in rows]
    # ---------- 采集监控 ----------
    def log_harvest(self, session_id, plugin, question, status, reason,
                    detail="", pattern_id=None, elapsed_ms=0):
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO harvest_log (session_id,plugin,question,status,reason,"
                " detail,pattern_id,elapsed_ms,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (session_id, plugin or "-", (question or "")[:300], status,
                 reason or "", (detail or "")[:500], pattern_id,
                 int(elapsed_ms or 0), time.time()))

    def harvest_stats(self, days=7):
        """采集成功率监控。"""
        since = time.time() - days * 86400
        with self._lock, self._conn() as c:
            total = c.execute(
                "SELECT COUNT(*) FROM harvest_log WHERE created_at>=?",
                (since,)).fetchone()[0]
            ok_n = c.execute(
                "SELECT COUNT(*) FROM harvest_log WHERE created_at>=? AND status='ok'",
                (since,)).fetchone()[0]
            skip_n = c.execute(
                "SELECT COUNT(*) FROM harvest_log WHERE created_at>=? AND status='skip'",
                (since,)).fetchone()[0]
            fail_n = c.execute(
                "SELECT COUNT(*) FROM harvest_log WHERE created_at>=? AND status='fail'",
                (since,)).fetchone()[0]
            by_reason = [dict(r) for r in c.execute(
                "SELECT status, reason, COUNT(*) n FROM harvest_log "
                "WHERE created_at>=? GROUP BY status, reason ORDER BY n DESC",
                (since,)).fetchall()]
            recent_fail = [dict(r) for r in c.execute(
                "SELECT question, reason, detail, created_at FROM harvest_log "
                "WHERE created_at>=? AND status='fail' ORDER BY id DESC LIMIT 10",
                (since,)).fetchall()]
        # 成功率的分母只算「该采集的」：nl2s 成功查询
        should = ok_n + fail_n
        rate = round(ok_n * 100.0 / should, 1) if should else 100.0
        return {
            "days": days,
            "total_attempts": total,
            "ok": ok_n, "skip": skip_n, "fail": fail_n,
            "should_harvest": should,
            "success_rate": rate,
            "healthy": rate >= 99.0,
            "by_reason": by_reason,
            "recent_failures": recent_fail,
        }