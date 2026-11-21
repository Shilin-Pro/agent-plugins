# -*- coding: utf-8 -*-
"""测试基础设施：临时环境、临时库、HTTP 服务线程。

刻意只用标准库：验收用例要能在干净机器上跑，不引入 pytest 依赖。
"""
import contextlib
import json
import os
import sqlite3
import sys
import threading
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@contextlib.contextmanager
def env(**pairs):
    old = {k: os.environ.get(k) for k in pairs}
    try:
        for k, v in pairs.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def http(method, url, obj=None, headers=None, timeout=30):
    """返回 (status, headers dict, parsed_body)。非 2xx 也返回而不抛异常。"""
    data = None
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    if obj is not None:
        data = json.dumps(obj).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = raw
            return r.status, dict(r.headers), body
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = raw
        return e.code, dict(e.headers), body


@contextlib.contextmanager
def serve(http_server):
    t = threading.Thread(target=http_server.serve_forever, daemon=True)
    t.start()
    try:
        yield "http://127.0.0.1:%d" % http_server.server_address[1]
    finally:
        http_server.shutdown()
        http_server.server_close()


def seed_kb(db_path, title="员工差旅报销制度",
            parent="## 住宿标准\n一线城市员工出差住宿标准为每晚不超过 500 元，超标部分自理。",
            child="一线城市员工出差住宿标准为每晚不超过 500 元。",
            heading="住宿标准"):
    """写入一条纯关键词可命中的知识库分块（不依赖 Ollama）。"""
    from plugins.kb.kbcore.kbstore import KBStore
    st = KBStore(db_path)
    doc_id = st.add_doc(title, "/team/" + title + ".md", "md",
                        len(parent), "team-hash-" + title)
    st.add_chunks(doc_id, [(0, parent, child, heading, None)])
    st.close()
    return doc_id


def read_usage(db_path):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT user_id, role, plugin, intent, ok FROM usage_log "
            "ORDER BY id DESC LIMIT 20").fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def read_audit(db_path):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT plugin, action, ok FROM audit ORDER BY id DESC LIMIT 20").fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()
