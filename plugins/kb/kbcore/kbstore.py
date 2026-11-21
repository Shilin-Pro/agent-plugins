# -*- coding: utf-8 -*-
"""kb 自带存储：data/kb/kb.sqlite（插件自包含，不依赖 platform_app）。

为什么不让 platform_app.store 管：
  知识库数据是 kb 插件的私有资产，插件对存储自持（和 e2s 自持 catalog 文件
  同理）——契约层不反向依赖平台层。平台页要展示时走 kb 的 status/search 信封。

表：
  kb_doc    文档级（标题/路径/格式/字符数/内容哈希——重复导入幂等）
  kb_chunk  分块级（父子两层：parent 喂 LLM，child 用于检索；embedding 存
            float32 BLOB，numpy.tobytes()/frombuffer 往返）

连接模式与 platform_app/store.py 一致：单连接 + RLock + WAL（审计 P1 #10 的结论）。
"""
import os
import sqlite3
import threading

from .. import _paths

DEFAULT_DB = os.path.join(_paths.DEFAULT_KB_DIR, "kb.sqlite")


def _resolve_db():
    """每次实例化时解析库路径（环境变量/.env 优先于默认值）。

    不能在 import 时固化：测试要在运行时切临时库，环境变量后设就失效
    （实测踩过：import 固化导致测试写进了真实 data/kb/kb.sqlite）。
    """
    return os.environ.get("KB_DB_PATH") or _paths.read_env_value("KB_DB_PATH") \
        or DEFAULT_DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_doc (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  path TEXT NOT NULL,
  fmt TEXT NOT NULL,
  chars INTEGER NOT NULL DEFAULT 0,
  chunks INTEGER NOT NULL DEFAULT 0,
  embed_model TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_chunk (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  parent TEXT NOT NULL,
  child TEXT NOT NULL,
  heading TEXT NOT NULL DEFAULT '',
  embedding BLOB,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kb_chunk_doc ON kb_chunk(doc_id);
"""


class KBStore(object):
    """kb 专属 SQLite。线程安全（单连接 + 锁），离线可测（传临时路径）。"""

    def __init__(self, path=None):
        self.path = path or _resolve_db()
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._lock = threading.RLock()
        self._conn_obj = None
        with self._lock, self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self):
        if self._conn_obj is None:
            conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._conn_obj = conn
        return context(self._conn_obj)

    # ---------- 写 ----------
    def add_doc(self, title, path, fmt, chars, content_hash, embed_model=""):
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO kb_doc(title, path, fmt, chars, chunks, embed_model,"
                " content_hash, created_at) VALUES (?,?,?,?,0,?,?,?)",
                (title, path, fmt, chars, embed_model, content_hash,
                 _now()))
            return cur.lastrowid

    def add_chunks(self, doc_id, items):
        """items: [(seq, parent, child, heading, vec_bytes|None)]；返回条数。"""
        now = _now()
        with self._lock, self._conn() as c:
            c.executemany(
                "INSERT INTO kb_chunk(doc_id, seq, parent, child, heading,"
                " embedding, created_at) VALUES (?,?,?,?,?,?,?)",
                [(doc_id, seq, parent, child, heading, vec, now)
                 for seq, parent, child, heading, vec in items])
            c.execute("UPDATE kb_doc SET chunks = chunks + ? WHERE id = ?",
                      (len(items), doc_id))
            return len(items)

    def has_hash(self, content_hash):
        with self._lock, self._conn() as c:
            row = c.execute("SELECT id, title FROM kb_doc WHERE content_hash = ?",
                            (content_hash,)).fetchone()
            return (row["id"], row["title"]) if row else None

    # ---------- 读 ----------
    def all_chunks(self):
        """[(id, doc_id, doc_title, seq, parent, child, heading, embedding_bytes|None)]"""
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT ch.id, ch.doc_id, d.title, ch.seq, ch.parent, ch.child,"
                " ch.heading, ch.embedding"
                " FROM kb_chunk ch JOIN kb_doc d ON d.id = ch.doc_id"
                " ORDER BY ch.id").fetchall()
            return [tuple(r) for r in rows]

    def stats(self):
        with self._lock, self._conn() as c:
            docs = c.execute("SELECT COUNT(*) AS n FROM kb_doc").fetchone()["n"]
            chunks = c.execute("SELECT COUNT(*) AS n FROM kb_chunk").fetchone()["n"]
            embedded = c.execute(
                "SELECT COUNT(*) AS n FROM kb_chunk WHERE embedding IS NOT NULL"
            ).fetchone()["n"]
            titles = c.execute("SELECT title FROM kb_doc ORDER BY id").fetchall()
            return {"docs": docs, "chunks": chunks, "embedded": embedded,
                    "titles": [t["title"] for t in titles]}

    def close(self):
        with self._lock:
            if self._conn_obj is not None:
                try:
                    self._conn_obj.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn_obj = None


class context(object):
    """sqlite3 连接的轻量上下文管理器（不自动 commit——调用方显式 commit）。"""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        return False


def _now():
    import time
    return time.time()
