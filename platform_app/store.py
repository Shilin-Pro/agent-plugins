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
  scope TEXT                      -- 角色范围：避免跨角色复用别人沉淀的 SQL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_qp ON query_pattern(question_norm, db);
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
"""


def _migrate(conn):
    """给老库补列。SQLite 不支持 ADD COLUMN IF NOT EXISTS，只能先查。"""
    def cols(table):
        try:
            return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table).fetchall()}
        except Exception:
            return set()
    for table, add in (("audit", [("user_id", "TEXT"), ("dept", "TEXT"),
                                  ("role", "TEXT"), ("error_code", "TEXT")]),
                       ("sessions", [("user_id", "TEXT")]),
                       ("users", [("password_hash", "TEXT")]),
                       ("query_pattern", [("sql_fp", "TEXT"),
                                          ("data_version", "TEXT"),
                                          ("scope", "TEXT")])):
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


class Store(object):
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._lock = threading.Lock()

        with self._conn() as c:
            c.executescript(SCHEMA)
            _migrate(c)
        self._seed_users()

    def _seed_users(self):
        """首次启动灌入默认角色。

        以前没有登录系统，靠前端选身份；现在每个账号都有口令（PBKDF2 哈希），
        默认口令来自 PLATFORM_DEFAULT_PASSWORD，部署前必须改掉。
        """
        from . import auth
        pwd_hash = auth.hash_password(auth.default_password())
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

    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    # ---------- 会话 ----------
    def create_session(self, title="", user_id=None):
        sid = "s_" + str(int(time.time() * 1000)) + "_" + os.urandom(2).hex()
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO sessions (id,title,user_id,created_at,updated_at) "
                      "VALUES (?,?,?,?,?)", (sid, title or "新会话", user_id, now, now))
        return sid

    def list_sessions(self, limit=50, user_id=None):
        """user_id 非空时只列该用户的会话（数据隔离）。"""
        sql = ("SELECT s.id, s.title, s.created_at, s.updated_at, "
               "(SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) AS n "
               "FROM sessions s")
        args = []
        if user_id:
            sql += " WHERE s.user_id=?"
            args.append(user_id)
        sql += " ORDER BY s.updated_at DESC LIMIT ?"
        args.append(limit)
        with self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def rename_session(self, sid, title):
        with self._lock, self._conn() as c:
            c.execute("UPDATE sessions SET title=?, updated_at=? WHERE id=?",
                      (title, time.time(), sid))

    def delete_session(self, sid):
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM messages WHERE session_id=?", (sid,))
            c.execute("DELETE FROM sessions WHERE id=?", (sid,))

    def session_owner(self, sid):
        """会话归属。返回 None 表示不存在或老数据（升级前没有 user_id）。"""
        if not sid:
            return None
        with self._conn() as c:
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
            c.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, sid))
            return cur.lastrowid

    def list_messages(self, sid, limit=200):
        with self._conn() as c:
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

    # ---------- 审计 ----------
    def add_audit(self, sid, plugin, action, params, ok, detail="", elapsed_ms=0):
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO audit (session_id,plugin,action,params,ok,detail,elapsed_ms,created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (sid, plugin, action, json.dumps(params or {}, ensure_ascii=False),
                 1 if ok else 0, (detail or "")[:2000], int(elapsed_ms or 0), time.time()))

    def list_audit(self, limit=100):
        with self._conn() as c:
            rows = c.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?",
                             (limit,)).fetchall()
        return [dict(r) for r in rows]
    # ---------- 用户 / 角色 ----------
    def list_users(self):
        """只返回展示用字段。**不含 password_hash**，避免顺手序列化出去。"""
        with self._conn() as c:
            rows = c.execute(
                "SELECT id,name,dept,role FROM users ORDER BY role").fetchall()
        return [dict(r) for r in rows]

    def get_user(self, uid):
        with self._conn() as c:
            r = c.execute(
                "SELECT id,name,dept,role FROM users WHERE id=?", (uid,)).fetchone()
        return dict(r) if r else None

    # ---------- 登录与会话 ----------
    def verify_login(self, uid, password):
        """口令正确返回用户（不含哈希），否则 None。"""
        from . import auth
        with self._conn() as c:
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
        """token 有效返回用户；过期/不存在返回 None。"""
        if not token:
            return None
        now = time.time()
        with self._lock, self._conn() as c:
            r = c.execute(
                "SELECT user_id,expires_at FROM web_session WHERE token=?",
                (token,)).fetchone()
            if not r or float(r["expires_at"]) < now:
                return None
            c.execute("UPDATE web_session SET last_seen=? WHERE token=?", (now, token))
            u = c.execute(
                "SELECT id,name,dept,role FROM users WHERE id=?", (r["user_id"],)).fetchone()
        return dict(u) if u else None

    def delete_web_session(self, token):
        if not token:
            return
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM web_session WHERE token=?", (token,))

    # ---------- 使用日志 ----------
    def log_usage(self, user, session_id, plugin, intent, question, ok,
                  error_code="", elapsed_ms=0, llm_hops=0, prompt_chars=0):
        user = user or {}
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO usage_log (user_id,dept,role,session_id,plugin,intent,"
                " question,ok,error_code,elapsed_ms,llm_hops,prompt_chars,created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (user.get("id"), user.get("dept"), user.get("role"), session_id,
                 plugin or "-", intent or "", (question or "")[:500],
                 1 if ok else 0, error_code or "", int(elapsed_ms or 0),
                 int(llm_hops or 0), int(prompt_chars or 0), time.time()))

    def usage_summary(self, days=30):
        """总览：调用次数、成功率、平均耗时、按插件/部门/角色分布。"""
        since = time.time() - days * 86400
        out = {}
        with self._conn() as c:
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
        """
        since = time.time() - days * 86400
        with self._conn() as c:
            rows = c.execute(
                "SELECT question, COUNT(*) n, SUM(ok) ok, AVG(elapsed_ms) avg_ms, "
                "       MAX(created_at) last_at, MIN(plugin) plugin "
                "FROM usage_log WHERE created_at>=? AND question<>'' "
                "GROUP BY question ORDER BY n DESC, last_at DESC LIMIT ?",
                (since, limit)).fetchall()
        return [dict(r) for r in rows]

    def failure_breakdown(self, days=30):
        """失败原因归类：直接指向该改哪里。"""
        since = time.time() - days * 86400
        with self._conn() as c:
            rows = c.execute(
                "SELECT error_code, plugin, COUNT(*) n FROM usage_log "
                "WHERE created_at>=? AND ok=0 GROUP BY error_code, plugin ORDER BY n DESC",
                (since,)).fetchall()
        return [dict(r) for r in rows]

    def intent_hotspots(self, days=30, limit=12):
        """意图热点：按关键词看大家在问什么类型的问题。"""
        since = time.time() - days * 86400
        with self._conn() as c:
            rows = c.execute(
                "SELECT intent, COUNT(*) n, SUM(ok) ok FROM usage_log "
                "WHERE created_at>=? AND intent<>'' GROUP BY intent ORDER BY n DESC LIMIT ?",
                (since, limit)).fetchall()
        return [dict(r) for r in rows]

    def write_audit(self, days=60, limit=200):
        """写操作审计：谁、什么时候、改了什么、成没成功。"""
        since = time.time() - days * 86400
        with self._conn() as c:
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
        with self._conn() as c:
            rows = c.execute("SELECT * FROM saved_query ORDER BY id DESC LIMIT ?",
                             (limit,)).fetchall()
        return [dict(r) for r in rows]

    def delete_saved_query(self, qid):
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM saved_query WHERE id=?", (qid,))
    # ---------- 查询知识库 ----------
    def add_query_pattern(self, question, question_norm, db, sql_text,
                          tables, plugin, verified, creator, sql_fp="",
                          data_version="", scope=""):
        """写入沉淀。同一 (question_norm, db) 已存在时**更新**而不是丢弃。

        为什么必须更新：重新导入数据后 catalog 版本变了，旧模式的 SQL 可能
        引用已删除的列。只跳过会让缓存永远停在旧版本；更新则让它跟着数据走。
        """
        with self._lock, self._conn() as c:
            try:
                cur = c.execute(
                    "INSERT INTO query_pattern (question,question_norm,db,sql_text,"
                    " tables,plugin,verified,creator,created_at,last_used,sql_fp,"
                    " data_version,scope)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (question, question_norm, db, sql_text,
                     json.dumps(tables or [], ensure_ascii=False),
                     plugin, 1 if verified else 0, creator, time.time(),
                     time.time(), sql_fp, data_version, scope))
                return cur.lastrowid
            except sqlite3.IntegrityError:
                row = c.execute(
                    "SELECT id,data_version,scope,sql_fp FROM query_pattern "
                    "WHERE question_norm=? AND db=?", (question_norm, db)).fetchone()
                if not row:
                    return None
                # 完全没变：算重复，返回 None（监控里记为 duplicate，不刷"成功"）
                if ((row["data_version"] or "") == (data_version or "")
                        and (row["scope"] or "") == (scope or "")
                        and (row["sql_fp"] or "") == (sql_fp or "")):
                    return None
                c.execute(
                    "UPDATE query_pattern SET question=?,sql_text=?,tables=?,plugin=?,"
                    " verified=?,creator=?,last_used=?,sql_fp=?,data_version=?,scope=?,"
                    " stale=0 WHERE id=?",
                    (question, sql_text, json.dumps(tables or [], ensure_ascii=False),
                     plugin, 1 if verified else 0, creator, time.time(), sql_fp,
                     data_version, scope, row["id"]))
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
        with self._conn() as c:
            rows = c.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def get_pattern_by_norm(self, norm, db):
        with self._conn() as c:
            r = c.execute(
                "SELECT * FROM query_pattern WHERE question_norm=? AND db=?",
                (norm, db)).fetchone()
        return dict(r) if r else None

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

    def delete_pattern(self, pid):
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM query_pattern WHERE id=?", (pid,))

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
        with self._conn() as c:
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

    def top_patterns(self, limit=20):
        with self._conn() as c:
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
        with self._conn() as c:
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