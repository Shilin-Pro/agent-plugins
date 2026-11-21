# -*- coding: utf-8 -*-
"""kb 插件主体：企业知识库的导入 / 检索 / 统计。

职责边界（契约第 6 节）：
  ✅ md/txt/csv 文档导入（切分 + 本地向量化 + 入库）、混合检索带引用、统计
  ❌ 不生成 SQL、不碰业务数据库、不调用云端服务（向量化只走本机 Ollama）

AI 调度：本插件通过 manifest 被 orchestrator 自动发现，hop1 决策的 tools
里自动出现 kb——「报销流程是什么」路由到 kb，「销售额多少」路由到 nl2s，
调度零硬编码。

隐私（用户选定：纯本地）：向量化只指向本机 Ollama（KB_OLLAMA_BASE /
KB_EMBED_MODEL）；Ollama 不可用时导入直接失败（绝不静默降级成"没向量的库"），
检索侧若无向量则退化为纯关键词（不出网）。

导入边界（与 e2s 同款，审计 P1 #16 的教训）：
  只允许 data/uploads（默认）或 KB_ALLOWED_ROOTS 显式配置的目录；
  重复导入按内容 sha256 幂等跳过；单文件 ≤10MB、单次 ≤20 个文件、
  单次 ≤ KB_MAX_CHUNKS(默认 400) 个分块。
"""
from . import _paths

_paths.fix_stdio()

import hashlib  # noqa: E402
import glob  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import time  # noqa: E402

from pluginlib import fail, ERRORS  # noqa: E402
from pluginlib.validate import guarded, load_manifest  # noqa: E402

from . import kbcore  # noqa: E402
from .kbcore import chunker, embedder, retriever  # noqa: E402
from .kbcore.kbstore import KBStore  # noqa: E402

PLUGIN_DIR = _paths.PLUGIN_DIR
MANIFEST = load_manifest(PLUGIN_DIR)

PLUGIN = "kb"
VERSION = MANIFEST.get("version") or "1.0.0"

ALLOWED_EXTS = (".md", ".txt", ".csv")
DEFAULT_TITLE_FMT = "{stem}"


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or _paths.read_env_value(name) or default)
    except (TypeError, ValueError):
        return default


MAX_FILES = max(1, _env_int("KB_MAX_FILES", 20))
MAX_FILE_MB = max(1, _env_int("KB_MAX_FILE_MB", 10))
MAX_CHUNKS = max(1, _env_int("KB_MAX_CHUNKS", 400))


def allowed_roots():
    """允许导入的根目录（realpath）。与 e2s.allowed_roots 同款。"""
    raw = (os.environ.get("KB_ALLOWED_ROOTS") or "").strip()
    if not raw:
        raw = _paths.read_env_value("KB_ALLOWED_ROOTS") or ""
    parts = [x.strip().strip('"').strip("'") for x in
             raw.replace("\n", ";").replace(",", ";").split(";")]
    roots = [os.path.realpath(p) for p in parts if p] or \
        [os.path.realpath(_paths.DEFAULT_UPLOAD_DIR)]
    return roots


def _path_allowed(path):
    rp = os.path.realpath(path)
    return any(rp == r or rp.startswith(r + os.sep) for r in allowed_roots()), rp


def _read_text(path):
    """读文本：utf-8 优先，失败退 gbk（中文 Windows 导出的 txt 常见）。"""
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc), raw
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace"), raw


def _resolve_files(path):
    """path -> 文件列表（含存在性/扩展名/大小校验）。返回 (files, err)。"""
    p = (path or "").strip()
    if not p:
        return None, "缺少 path 参数"
    ok_path, rp = _path_allowed(p)
    if not ok_path:
        return None, ("PATH_NOT_ALLOWED",
                      "路径不在允许导入的目录内：%s\n允许的根目录：%s"
                      % (p, "\n".join(allowed_roots())))
    if os.path.isdir(rp):
        files = []
        for ext in ALLOWED_EXTS:
            files.extend(glob.glob(os.path.join(rp, "*" + ext)))
        files = sorted(set(files))[:MAX_FILES]
        if not files:
            return None, ("UNSUPPORTED_FORMAT",
                          "目录里没有 %s 文件：%s" % ("/".join(ALLOWED_EXTS), rp))
        return files, None
    if not os.path.isfile(rp):
        return None, ("FILE_NOT_FOUND", "文件不存在：%s" % p)
    if not rp.lower().endswith(ALLOWED_EXTS):
        return None, ("UNSUPPORTED_FORMAT",
                      "只支持 %s（首版）；pdf/docx 属于二期" % "/".join(ALLOWED_EXTS))
    if os.path.getsize(rp) > MAX_FILE_MB * 1024 * 1024:
        return None, ("PARSE_FAILED",
                      "文件超过单文件上限 %dMB：%s" % (MAX_FILE_MB, p))
    return [rp], None


def _fmt_of(path):
    return os.path.splitext(path)[1].lower().lstrip(".")


def _ingest_one(store, path, title, embed_fn, t0, timeout_s):
    """单文件导入：读 → 切分 → 向量化 → 入库。返回 (dict 结果, fail 元组 or None)。"""
    text, raw = _read_text(path)
    h = hashlib.sha256(raw).hexdigest()
    dup = store.has_hash(h)
    if dup:
        return {"doc": dup[1], "chunks": 0, "skipped": "内容与文档 #%d 重复，已跳过" % dup[0]}, None

    fmt = _fmt_of(path)
    blocks = chunker.chunk_document(text, fmt)
    if not blocks:
        return None, ("PARSE_FAILED", "文档切不出任何段落：%s" % path)
    if len(blocks) > MAX_CHUNKS:
        return None, ("PARSE_FAILED",
                      "文档分块数 %d 超过单次上限 %d（拆小后分批导入）"
                      % (len(blocks), MAX_CHUNKS))

    children = []
    for i, b in enumerate(blocks):
        for c in b["children"]:
            children.append((i, b["parent"], c, b["heading"]))
    try:
        vecs = embed_fn([c for _s, _p, c, _h in children])
    except embedder.EmbedError as e:
        return None, ("KB_UNAVAILABLE",
                      "文档已切分（%d 块）但向量化失败：%s\n"
                      "导入未入库——检查本机 Ollama 是否在跑、是否已 `ollama pull %s`"
                      % (len(children), e, embedder.model()))

    title = title or os.path.splitext(os.path.basename(path))[0]
    doc_id = store.add_doc(title, path, fmt, len(text), h, embedder.model())
    items = [(seq, parent, child, heading,
              bytes(array) if (array := _to_bytes(v)) is not None else None)
             for (seq, parent, child, heading), v in zip(children, vecs)]
    n = store.add_chunks(doc_id, items)
    return {"doc": title, "doc_id": doc_id, "chunks": n,
            "chars": len(text), "fmt": fmt,
            "elapsed_ms": int((time.time() - t0) * 1000)}, None


def _to_bytes(vec):
    try:
        import struct
        return struct.pack("%df" % len(vec), *vec)
    except Exception:  # noqa: BLE001
        return None


def _run(params, ctx):
    ctx = ctx or {}
    t0 = time.time()
    mode = (params.get("mode") or "search").strip().lower()
    timeout_s = int(ctx.get("timeout_s") or 120)

    # hop1 的 LLM 会把 mode 幻觉成别的词（实测：把"导入知识库"路由到 kb
    # 却带 mode=import——那是 e2s 的词汇）。做一次宽容归一，归不动的才拒。
    _MODE_ALIASES = {
        "import": "ingest", "导入": "ingest", "ingest": "ingest",
        "search": "search", "查询": "search", "检索": "search", "find": "search",
        "status": "status", "统计": "status",
    }
    mode = _MODE_ALIASES.get(mode, "")
    if mode not in ("search", "ingest", "status"):
        return fail("BAD_PARAMS", "mode 只支持 search/ingest/status，收到无法识别的值",
                    "导入文档用 mode=ingest；检索用 search；统计用 status",
                    plugin=PLUGIN, version=VERSION, elapsed_ms=0)

    if mode == "status":
        # 审计 P1 #10：每次 KBStore 新建 SQLite 连接，用完必须 close（含异常路径）。
        store = KBStore()
        try:
            st = store.stats()
        finally:
            store.close()
        return _ok({
            "docs": st["docs"], "chunks": st["chunks"], "embedded": st["embedded"],
            "titles": st["titles"],
            "embed_model": embedder.model(),
            "ollama_ready": embedder.available(),
        }, t0, **{})

    if mode == "ingest":
        files, err = _resolve_files(params.get("path"))
        if err:
            code, msg = err if isinstance(err, tuple) else ("BAD_PARAMS", err)
            return fail(code, msg, plugin=PLUGIN, version=VERSION,
                        elapsed_ms=_ms(t0))
        if not embedder.available():
            return fail("KB_UNAVAILABLE",
                        "本机 Ollama 不可用或未拉取向量模型 %s，导入被拒绝"
                        "（绝不静默导入没有向量的文档）" % embedder.model(),
                        "启动 Ollama 并执行 `ollama pull %s` 后重试"
                        % embedder.model(),
                        plugin=PLUGIN, version=VERSION, elapsed_ms=_ms(t0))
        store = KBStore()
        results, skipped = [], 0
        total_chunks = 0
        try:
            for fp in files:
                res, ferr = _ingest_one(store, fp, params.get("title"),
                                        embedder.embed, t0, timeout_s)
                if ferr:
                    code, msg = ferr
                    return fail(code, msg, plugin=PLUGIN, version=VERSION,
                                elapsed_ms=_ms(t0))
                total_chunks += res.get("chunks") or 0
                if res.get("skipped"):
                    skipped += 1
                results.append(res)
        finally:
            store.close()
        return _ok({
            "files": len(files), "docs": len(results) - skipped,
            "chunks": total_chunks, "skipped": skipped,
            "detail": results,
        }, t0, **{})

    # ---- mode = search
    question = (params.get("question") or "").strip()
    if not question:
        return fail("BAD_PARAMS", "mode=search 需要 question 参数",
                    "把用户原话原样传进来", plugin=PLUGIN, version=VERSION,
                    elapsed_ms=_ms(t0))
    top_k = params.get("top_k") or 4
    store = KBStore()
    try:
        try:
            hits = retriever.search(question, store, top_k=top_k)
        except embedder.EmbedError as e:
            return fail("KB_UNAVAILABLE",
                        "检索时向量化失败（本机 Ollama 异常）：%s" % str(e)[:150],
                        "稍后重试；库里有向量时检索依赖本机 Ollama",
                        plugin=PLUGIN, version=VERSION, elapsed_ms=_ms(t0))
        if not hits:
            return fail("NO_SCHEMA_FOUND",
                        "知识库里没有与「%s」相关的内容%s"
                        % (question[:40],
                           "" if store.stats()["chunks"] else "（知识库还是空的，先导入文档）"),
                        "换个说法；或用 kb mode=ingest 导入相关文档",
                        plugin=PLUGIN, version=VERSION, elapsed_ms=_ms(t0))
        return _ok({
            "path": "kb",
            "hits": hits,
            "refs": [h["ref"] for h in hits],
            "top_k": len(hits),
        }, t0, **{})
    finally:
        store.close()


def _ms(t0):
    return int((time.time() - t0) * 1000)


def _ok(data, t0, **meta):
    m = {"elapsed_ms": _ms(t0), "plugin": PLUGIN, "version": VERSION}
    m.update(meta)
    return {"ok": True, "data": data, "meta": m}


# 契约入口：pluginlib.guarded 保证参数校验 + 绝不抛异常 + 信封兜底
run = guarded(MANIFEST, _run)
