# -*- coding: utf-8 -*-
"""schema 知识块存储：切块 + 向量 + 检索。

为什么和 kb 共用一个 sqlite、但另开表
------------------------------------
用户 2026-11-21 定的方案：同库不同表。复用 bge-m3 和同一个 `data/kb/kb.sqlite`，
但**不复用 kb_chunk**——kb_chunk 是文档模型（doc_id/父子块/标题），
把表结构塞进去会污染文档问答的召回和统计口径（"知识库有多少块"会突然翻倍）。
所以：同文件、新表 `schema_chunk`。

为什么放在 pluginlib 而不是某个插件里
-----------------------------------
写的是 e2s（导入后建知识），读的是 nl2s（选表/生成）。
放任一插件里都会让另一个反向依赖；pluginlib 是两者都依赖的公共层。

向量化为什么自己实现一份
-----------------------
`plugins/kb/kbcore/embedder.py` 已经有一份，但那是 kb 的私有实现
（依赖 kb 的 _paths）。plugin 之间互相 import 会把边界搅乱，
这里保留一份薄封装（同样的环境变量名，行为一致），代价是 30 行重复。
"""
import array
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request

AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _bigrams(s):
    """中文 2-gram 集合（去空白、小写）；单字也保留，短问题不至于为空。"""
    s = re.sub(r"\s+", "", str(s or "").lower())
    if not s:
        return set()
    if len(s) == 1:
        return {s}
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _tokens(s):
    """英文/数字 token（字段名、表名、枚举值）。"""
    return {t.lower() for t in re.findall(r"[A-Za-z0-9_]{2,}", str(s or ""))}


def _condense_knowledge(text, limit=200):
    """把知识块压成能进 prompt 的短口径。

    只保留带业务约束的整行（必须/禁止/口径/状态/不计入…），
    不把整段六段式文档塞进 prompt——那是 8843 字符事故的来源。
    没有任何可执行行时退回首行，仍为空则截断原文。
    """
    strong = re.compile(
        r"必须|禁止|不能|不要|只允许|只能用|只需要|不计入|不纳入|排除|"
        r"口径|状态|红线|注意|单位")
    picked, weak = [], []
    for ln in (text or "").splitlines():
        s = ln.strip().lstrip("-* ").strip()
        if len(s) < 8 or s.startswith(("#", "|", "【")):
            continue
        if s.endswith(("：", ":")):
            continue          # 空标题，没有可执行信息
        (picked if strong.search(s) else weak).append(s)
    lines = picked or weak[:2]
    if not lines:
        return (text or "").strip()[:limit]
    out, used = [], 0
    for s in lines:
        add = len(s) + (1 if out else 0)
        if used + add > limit:
            break
        out.append(s)
        used += add
    return "；".join(out)[:limit]

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_chunk (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  db_name TEXT NOT NULL,
  kind TEXT NOT NULL,              -- table / column / metric / redline
  table_name TEXT NOT NULL DEFAULT '',
  heading TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '',
  content_sha TEXT NOT NULL,
  embedding BLOB,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_schema_db ON schema_chunk(db_name, kind);
CREATE UNIQUE INDEX IF NOT EXISTS uq_schema_chunk
  ON schema_chunk(db_name, kind, table_name, heading);
"""


def _env(name, default=""):
    """环境变量优先，其次 agent-plugins/.env。"""
    v = os.environ.get(name)
    if v:
        return v.strip()
    p = os.path.join(AGENT_ROOT, ".env")
    try:
        with open(p, encoding="utf-8-sig", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, val = line.split("=", 1)
                if k.strip() == name:
                    return val.strip().strip('"').strip("'")
    except OSError:
        pass
    return default


def db_path():
    """和 kb 用同一个库文件；SCHEMA_DB_PATH 可单独覆盖（测试用）。"""
    return (_env("SCHEMA_DB_PATH") or _env("KB_DB_PATH")
            or os.path.join(AGENT_ROOT, "data", "kb", "kb.sqlite"))


# ---------------------------------------------------------------- 向量化
def embed_model():
    return _env("KB_EMBED_MODEL", "bge-m3")


def embed_base():
    return (_env("KB_OLLAMA_BASE", "http://127.0.0.1:11434")).rstrip("/")


def embed_timeout():
    try:
        return max(5, int(_env("KB_EMBED_TIMEOUT", "60")))
    except ValueError:
        return 60


def embed_available():
    try:
        with urllib.request.urlopen(embed_base() + "/api/tags", timeout=3) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        names = {m.get("name", "").split(":")[0] for m in data.get("models") or []}
        return embed_model() in names
    except Exception:  # noqa: BLE001  探测只回答可达性
        return False


def embed_texts(texts):
    """向量化；失败抛异常，由调用方决定是否降级为"只存文本不存向量"。"""
    out = []
    for t in texts:
        req = urllib.request.Request(
            embed_base() + "/api/embeddings",
            data=json.dumps({"model": embed_model(), "prompt": t},
                            ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=embed_timeout()) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        vec = data.get("embedding")
        if not vec:
            raise RuntimeError("Ollama 没返回向量（检查模型 %s）" % embed_model())
        out.append([float(x) for x in vec])
    return out


def _to_blob(vec):
    return array.array("f", vec).tobytes()


def _from_blob(blob):
    a = array.array("f")
    a.frombytes(blob)
    return a


def cosine(a, b):
    """余弦相似度。纯 Python：schema 块通常几百条，够用且不引入 numpy 依赖。"""
    if not a or not b:
        return 0.0
    n = min(len(a), len(b))
    dot = 0.0
    na = 0.0
    nb = 0.0
    for i in range(n):
        x = a[i]
        y = b[i]
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / math.sqrt(na * nb)


def chunk_sha(text, payload=""):
    h = hashlib.sha256()
    h.update((text or "").encode("utf-8"))
    h.update(b"\x00")
    h.update((payload or "").encode("utf-8"))
    return h.hexdigest()[:32]


class SchemaStore(object):
    """schema_chunk 的读写。线程安全（单连接 + 锁），可传临时库离线测。"""

    def __init__(self, path=None):
        self.path = path or db_path()
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ 写
    def delete(self, db_name, kinds=None, tables=None, headings=None):
        """按维度删除知识块。三个过滤条件是 AND 关系。

        headings（2026-11-23 新增）：按块标题精确删，用于"撤回单张知识卡"
        ——学习卡写入时 heading 固定为 `card:<id>`，而 kind 是 rule/metric、
        table_name 为空，只靠 kinds/tables 做不到"只删这一张"。

        边界：headings 显式传空列表时**删 0 行**，不退化成删全库。
        这里和 tables 的语义不同（tables=[] 表示"只要全局块"），
        因为"没指定要删哪张卡"和"要删掉所有卡"不该是同一个意思。
        """
        sql = "DELETE FROM schema_chunk WHERE db_name=?"
        args = [db_name]
        if kinds:
            sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            args += list(kinds)
        if tables is not None:
            if tables:
                sql += " AND table_name IN (%s)" % ",".join("?" * len(tables))
                args += list(tables)
            else:
                sql += " AND table_name=''"
        if headings is not None:
            hs = [str(h).strip() for h in headings if str(h).strip()]
            if not hs:
                return 0
            sql += " AND heading IN (%s)" % ",".join("?" * len(hs))
            args += hs
        with self._lock:
            cur = self._conn.execute(sql, args)
            self._conn.commit()
            return cur.rowcount

    def upsert(self, db_name, chunks, do_embed=True):
        """写入/更新知识块。返回 {inserted, updated, skipped, embedded, embed_error}。

        skipped = 内容 sha 没变且已有向量，不重复向量化。
        向量化失败不抛：块仍然落库（只有 text），检索时降级成关键词匹配。
        """
        rows = []
        for c in chunks or []:
            text = (c.get("text") or "").strip()
            if not text:
                continue
            payload = c.get("payload") or ""
            rows.append({
                "kind": c.get("kind") or "table",
                "table_name": c.get("table_name") or "",
                "heading": c.get("heading") or "",
                "text": text,
                "payload": payload,
                "sha": chunk_sha(text, payload),
            })
        stat = {"inserted": 0, "updated": 0, "skipped": 0,
                "embedded": 0, "embed_error": ""}
        if not rows:
            return stat

        with self._lock:
            old = {}
            for r in self._conn.execute(
                    "SELECT kind, table_name, heading, content_sha, embedding "
                    "FROM schema_chunk WHERE db_name=?", (db_name,)):
                old[(r["kind"], r["table_name"], r["heading"])] = (
                    r["content_sha"], r["embedding"])

        todo, todo_idx = [], []
        for i, r in enumerate(rows):
            prev = old.get((r["kind"], r["table_name"], r["heading"]))
            if prev and prev[0] == r["sha"] and prev[1] is not None:
                stat["skipped"] += 1
                continue
            todo.append(r["text"])
            todo_idx.append(i)

        vectors = {}
        if do_embed and todo:
            try:
                for i, vec in zip(todo_idx, embed_texts(todo)):
                    vectors[i] = vec
                stat["embedded"] = len(vectors)
            except Exception as e:  # noqa: BLE001  Ollama 挂了不该让导入失败
                stat["embed_error"] = "%s: %s" % (type(e).__name__, e)

        now = time.time()
        with self._lock:
            for i, r in enumerate(rows):
                prev = old.get((r["kind"], r["table_name"], r["heading"]))
                blob = _to_blob(vectors[i]) if i in vectors else (
                    prev[1] if prev and prev[0] == r["sha"] else None)
                if prev:
                    self._conn.execute(
                        "UPDATE schema_chunk SET text=?, payload=?, content_sha=?,"
                        " embedding=?, created_at=? WHERE db_name=? AND kind=?"
                        " AND table_name=? AND heading=?",
                        (r["text"], r["payload"], r["sha"], blob, now, db_name,
                         r["kind"], r["table_name"], r["heading"]))
                    stat["updated"] += 1
                else:
                    self._conn.execute(
                        "INSERT INTO schema_chunk (db_name, kind, table_name, heading,"
                        " text, payload, content_sha, embedding, created_at)"
                        " VALUES (?,?,?,?,?,?,?,?,?)",
                        (db_name, r["kind"], r["table_name"], r["heading"],
                         r["text"], r["payload"], r["sha"], blob, now))
                    stat["inserted"] += 1
            self._conn.commit()
        return stat

    def replace_db(self, db_name, chunks, do_embed=True):
        """整库重建知识块：先 upsert（内容没变不重算向量），再删掉本次没出现的旧块。

        为什么不"先删后插"：删了就没有 sha 可比，每次导入都要把所有块重新
        向量化一遍（十几到上百次 Ollama 调用），而绝大多数块根本没变。
        """
        stat = self.upsert(db_name, chunks, do_embed=do_embed)
        keys = set()
        for c in chunks or []:
            if (c.get("text") or "").strip():
                keys.add((c.get("kind") or "table",
                          c.get("table_name") or "",
                          c.get("heading") or ""))
        deleted = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, table_name, heading FROM schema_chunk WHERE db_name=?",
                (db_name,)).fetchall()
            for r in rows:
                k = (r["kind"], r["table_name"], r["heading"])
                if k in keys:
                    continue
                self._conn.execute(
                    "DELETE FROM schema_chunk WHERE db_name=? AND kind=?"
                    " AND table_name=? AND heading=?", (db_name,) + k)
                deleted += 1
            self._conn.commit()
        stat["deleted"] = deleted
        return stat

    # ------------------------------------------------------------ 读
    def stats(self, db_name=None):
        sql = ("SELECT db_name, kind, COUNT(*) n,"
               " SUM(CASE WHEN embedding IS NULL THEN 1 ELSE 0 END) no_vec"
               " FROM schema_chunk")
        args = []
        if db_name:
            sql += " WHERE db_name=?"
            args.append(db_name)
        sql += " GROUP BY db_name, kind ORDER BY db_name, kind"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def search(self, db_name, query_vec, kind=None, k=5, min_score=0.0):
        """按余弦召回。返回 [{score, kind, table_name, heading, text, payload}]。"""
        if not query_vec:
            return []
        sql = ("SELECT kind, table_name, heading, text, payload, embedding"
               " FROM schema_chunk WHERE db_name=? AND embedding IS NOT NULL")
        args = [db_name]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        scored = []
        for r in rows:
            s = cosine(query_vec, _from_blob(r["embedding"]))
            if s >= min_score:
                scored.append((s, dict(r)))
        scored.sort(key=lambda x: -x[0])
        out = []
        for s, d in scored[:max(1, k)]:
            d.pop("embedding", None)
            d["score"] = round(float(s), 4)
            out.append(d)
        return out

    def search_text(self, db_name, query, k=5, kinds=None, min_score=0.01,
                    embed=True):
        """按「查询文本」混合召回 schema 知识块（向量 + 关键词）。

        为什么加：e2s 已把表结构/口径/红线切成 schema_chunk，但此前只有
        `search(query_vec=...)`，nl2s 侧没有稳定入口；SQL 对齐失败后需要
        "按问题关键词重新捞相关块"。本方法对调用方隐藏 embedding 细节：
          - 有 embedding 服务：0.65*向量 + 0.35*关键词，语义词命中更好；
          - 没有/失败：纯关键词（中文 2-gram + 英文 token），零外部依赖。
        embed=False：请求前预取走纯关键词，避免 Ollama 不可达时每条查询
        都先等 3 秒探测（sql_review 的二次检索仍默认开启向量）。
        返回 [{score, kind, table_name, heading, text, payload, via}]。
        """
        query = str(query or "").strip()
        if not query:
            return []
        vec = []
        if embed and embed_available():
            try:
                vs = embed_texts([query])
                vec = (vs or [[]])[0] or []
            except Exception:  # noqa: BLE001  向量不可用→关键词兜底
                vec = []
        rows = self.chunks(db_name)
        if kinds:
            rows = [r for r in rows if r.get("kind") in kinds]
        q_bg = _bigrams(query)
        q_tk = _tokens(query)
        scored = []
        for r in rows:
            text = "%s %s %s" % (r.get("heading") or "",
                                 r.get("table_name") or "",
                                 r.get("text") or "")
            kw = 0.0
            if q_bg or q_tk:
                have_bg = _bigrams(text)
                have_tk = _tokens(text)
                hit_bg = len(q_bg & have_bg) / max(1, len(q_bg))
                hit_tk = len(q_tk & have_tk) / max(1, len(q_tk))
                kw = 0.6 * hit_bg + 0.4 * hit_tk
            vs = 0.0
            if vec and r.get("embedding") is not None:
                try:
                    vs = cosine(vec, _from_blob(r["embedding"]))
                except Exception:  # noqa: BLE001
                    vs = 0.0
            score = (0.65 * vs + 0.35 * kw) if vec and vs else kw
            if score >= min_score:
                d = {k: r.get(k) for k in
                     ("kind", "table_name", "heading", "text", "payload")}
                d["score"] = round(float(score), 4)
                d["via"] = "vector+keyword" if vs else "keyword"
                scored.append(d)
        scored.sort(key=lambda x: -x["score"])
        return scored[:max(1, int(k))]

    def chunks(self, db_name, kind=None, table_name=None):
        """原样取块（不排序、不算相似度），给"看知识库内容"用。"""
        sql = "SELECT kind, table_name, heading, text, payload FROM schema_chunk WHERE db_name=?"
        args = [db_name]
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if table_name:
            sql += " AND table_name=?"
            args.append(table_name)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def glossary_hits(self, db_name, question, k=2, budget_chars=900,
                      exclude_terms=None):
        """把 schema 知识块转成 prompt 的 glossary_hits 格式。

        供 nl2s 的「阶段 b0b」预取使用。此前这里直接 import
        `plugins.kb.kbcore.kbstore.KBStore` 去读 kb 插件的私有表，违反
        「插件只依赖契约/公共层」的边界；现在统一走 pluginlib 的
        SchemaStore（e2s 写入的 schema_chunk），nl2s 不再依赖 kb 内部模块。

        返回 [{term, tables, formula, source}]，已按预算裁剪。
        """
        try:
            k = max(1, int(k))
        except (TypeError, ValueError):
            k = 2
        try:
            budget = max(0, int(budget_chars))
        except (TypeError, ValueError):
            budget = 0
        if budget <= 0:
            return []
        rows = self.search_text(
            db_name, question, k=max(k * 2, k),
            kinds=("table", "column", "metric", "redline", "rule"),
            embed=False)
        skip = {str(x) for x in (exclude_terms or []) if str(x).strip()}
        out, seen, used = [], set(), 0
        for r in rows:
            if len(out) >= k:
                break
            text = str(r.get("text") or "")
            heading = str(r.get("heading") or "").strip()
            tname = str(r.get("table_name") or "").strip()
            # 不要把内部 id 直接写进 prompt：card:15 / metric:xxx 对人没意义。
            if heading.startswith("card:"):
                term = "经验规则"
            elif ":" in heading and heading.split(":", 1)[1].strip():
                term = heading.split(":", 1)[1].strip()
            else:
                term = heading or tname or "表结构知识"
            if term in skip or term in seen:
                continue
            tables = [tname] if tname else sorted(set(
                re.findall(r"\b\d{2}_[a-z_]+\b", text)))[:4]
            formula = _condense_knowledge(text, limit=220)
            if not formula:
                continue
            # 与 prompt_builder 的 "- term：用 tables，参考口径 formula" 对齐
            cost = len(term) + len("、".join(tables[:4])) + len(formula) + 12
            if used + cost > budget:
                continue
            seen.add(term)
            used += cost
            out.append({"term": term, "tables": tables[:4], "formula": formula,
                        "source": "schema_chunk"})
        return out
