# -*- coding: utf-8 -*-
"""FAQ + RAG 复合检索：e2s schema prompt 抽离的口径知识，按需注入 SQL 生成 prompt。

背景（为什么做这个）：
  e2s 能力底座的 build_schema_prompt 产出过一份 8000+ 字符的完整 prompt——
  业务术语公式、口径映射、时间基准、一对多警告、枚举规则，这些防错知识
  此前没进 nl2s 主链路，实测暴露的口径错误（客单价分母、GMV 冒充销售额、
  相对时间查 0 行）大多源于此。整份塞回去已被实测否掉：num_ctx=4096 下
  截断 65%，模型编造列名。所以改成「按需取用」：

复合策略（两层）：
  1. FAQ 精确层：问题命中条目的「变体/问题核心」子串 → 确定性命中，纯 Python
     <1ms、零网络。变体是人工精选的触发词表（如「最近7天」「客单价」），
     覆盖高频问法——这是主判据。
  2. RAG 语义层：FAQ 未命中时，问题向量 vs 条目向量余弦（本地 Ollama bge-m3，
     文档不出内网）。条目向量缓存到 .vec_cache.json（按条目内容 sha256 幂等，
     改一条只重算一条）。Ollama 不可用/超时 → 降级纯关键词排序，绝不阻塞
     主链路（探测失败后进程级冷却 RAG_COOLDOWN_S，避免每查一次等一次超时）。

输出：glossary_hits 兼容格式 {term, tables, formula}——直接追加进
prompt_builder.build_prompt 的 glossary_hits 通道，注入逻辑零改动；
与 selector.load_glossary 的既有术语按 term 去重（glossary 优先，FAQ 纯增量）。

知识文档：data/faq/<db>/*.md，条目格式见 data/faq/excel_import/faq_口径.md 头注。
生成工具：python -m plugins.nl2s.faq_import（e2s prompt → 草稿 → 人工校准）。

配置（环境变量 / agent-plugins/.env）：
  NL2S_FAQ          默认 1；0 关闭整个 FAQ 层（回滚开关）
  NL2S_FAQ_RAG      默认 1；0 关闭 RAG 语义层（只用 FAQ 精确层）
  NL2S_FAQ_TOPK     默认 2；单次最多注入条数（控 prompt 预算）
  KB_OLLAMA_BASE / KB_EMBED_MODEL / KB_EMBED_TIMEOUT   与 kb 插件同一套配置
"""
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.dirname(os.path.dirname(_HERE))           # agent-plugins/
DEFAULT_FAQ_ROOT = os.path.join(_AGENT_ROOT, "data", "faq")

FAQ_MIN_TOKEN = 0.34        # token 命中率兜底阈值（仅降级路径用）
RAG_MIN_SCORE = 0.55        # RAG 余弦命中阈值
KEYWORD_FALLBACK_MIN = 0.50  # RAG 不可用时关键词兜底阈值（低于此值相关性不足，
                            # 注入只会挤占 prompt 表结构预算，实测 0.2 的泛化命中
                            # 会把多表问题的 JOIN 表挤掉）
FORMULA_MAX = 160           # 注入 formula 最大字符（控 2000 字符预算，防挤占表结构）
RAG_COOLDOWN_S = 300        # Ollama 失败后的进程级冷却

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9_]+")
_CJK_ONLY = re.compile(r"^[\u4e00-\u9fff]+$")
_Q_RX = re.compile(r"^###\s*Q\s*[:：]\s*(.+)$")
_FIELD_RX = re.compile(r"^(变体|表|字段|答|禁用)\s*[:：]\s*(.*)$")
# 从变体/问题里剥掉疑问词，留下「触发核心」（最近N天、客单价、一级分类…）
_STOPWORDS_RX = re.compile(
    r"(怎么算|怎么计算|如何计算|怎么|如何|是多少|多大|多少|是什么|什么意思|为什么|该用|要用|"
    r"哪些|哪个|以什么|为何|呢|吗|的|？|\?|。|，)")


class EmbedError(RuntimeError):
    """Ollama 不可达 / 模型缺失 / 返回非法。"""


# ---------------------------------------------------------------- 配置
def _env(name, default):
    v = os.environ.get(name)
    if v is None:
        v = _read_env_file().get(name)
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip()


_ENV_FILE_CACHE = None


def _read_env_file():
    """读 agent-plugins/.env（与 kb/其余插件同一份配置来源），进程内缓存。"""
    global _ENV_FILE_CACHE
    if _ENV_FILE_CACHE is None:
        out = {}
        p = os.path.join(_AGENT_ROOT, ".env")
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, _, v = line.partition("=")
                    out[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            pass
        _ENV_FILE_CACHE = out
    return _ENV_FILE_CACHE


def enabled():
    return _env("NL2S_FAQ", "1") not in ("0", "false", "False")


def rag_enabled():
    return _env("NL2S_FAQ_RAG", "1") not in ("0", "false", "False")


def _topk():
    try:
        return max(1, min(4, int(_env("NL2S_FAQ_TOPK", "2"))))
    except (TypeError, ValueError):
        return 2


# ---------------------------------------------------------------- tokenize
def tokenize(text):
    """与 selector 同思路：中文 1-gram + 2-gram，英文数字整词小写。
    独立实现，遵守「插件间不反向 import」约定。"""
    text = (text or "").lower()
    toks = []
    for m in _TOKEN_RE.finditer(text):
        w = m.group(0)
        if _CJK_ONLY.match(w):
            toks.extend(list(w))
            toks.extend(w[i:i + 2] for i in range(len(w) - 1))
        else:
            toks.append(w)
    return toks


# ---------------------------------------------------------------- 解析
def _core(text):
    """触发核心：剥疑问词/标点后剩下的实体词。「客单价怎么算？」→「客单价算」。"""
    return _STOPWORDS_RX.sub("", (text or "")).strip()


def _parse_md(text):
    """FAQ md → 条目列表。格式：### Q: 问题 / 变体: / 表: / 字段: / 答: / 禁用:"""
    entries, cur = [], None
    for raw in (text or "").splitlines():
        line = raw.strip()
        m = _Q_RX.match(line)
        if m:
            if cur:
                entries.append(cur)
            cur = {"question": m.group(1).strip(), "variants": [], "tables": [],
                   "fields": [], "answer": "", "ban": "", "source": ""}
            continue
        if cur is None:
            continue
        fm = _FIELD_RX.match(line)
        if fm:
            k, v = fm.group(1), fm.group(2).strip()
            if k in ("变体", "表", "字段"):
                cur[{"变体": "variants", "表": "tables", "字段": "fields"}[k]] = \
                    [x.strip() for x in re.split(r"[、,，;；]", v) if x.strip()]
            elif k == "答":
                cur["answer"] = v
            elif k == "禁用":
                cur["ban"] = v
        # 其他行（空行/说明）忽略——条目内不允许散文，保证注入文本可控
    if cur:
        entries.append(cur)
    for e in entries:
        e["id"] = hashlib.sha1(e["question"].encode("utf-8")).hexdigest()[:8]
        # 向量/检索全文：问题 + 变体 + 答（禁用不进向量，避免负面词干扰语义）
        e["_text"] = "；".join([e["question"]] + e["variants"] + [e["answer"]])
        e["_core_terms"] = [c for c in [_core(e["question"])] + [_core(v) for v in e["variants"]]
                            if len(c) >= 2]
    return entries


_MTIME_CACHE = {"key": None, "entries": []}


def load_entries(db, faq_root=None):
    """读 data/faq/<db>/*.md → 条目。目录不存在返回 []（降级为无 FAQ）。
    进程内缓存，按 (文件名, mtime, size) 组合键失效。"""
    d = os.path.join(faq_root or DEFAULT_FAQ_ROOT, str(db or ""))
    try:
        files = sorted(f for f in os.listdir(d)
                       if f.endswith(".md") and not f.startswith("."))
    except OSError:
        return []
    stat = []
    for fn in files:
        p = os.path.join(d, fn)
        try:
            stat.append((fn, int(os.path.getmtime(p) * 1000), os.path.getsize(p)))
        except OSError:
            pass
    key = (d, tuple(stat))
    if _MTIME_CACHE["key"] == key:
        return _MTIME_CACHE["entries"]
    entries = []
    for fn in files:
        try:
            with open(os.path.join(d, fn), encoding="utf-8") as f:
                parsed = _parse_md(f.read())
        except (OSError, UnicodeDecodeError):
            continue
        for e in parsed:
            e["source"] = fn
            entries.append(e)
    _MTIME_CACHE["key"] = key
    _MTIME_CACHE["entries"] = entries
    return entries


# ---------------------------------------------------------------- FAQ 精确层
def _faq_score(question, entry):
    """主判据：问题包含「触发核心」（变体/问题剥疑问词，≥2 字）→ 1.0。
    次级：token 命中率（仅排序与降级用）。"""
    q = (question or "").lower()
    if not q:
        return 0.0
    # 去空格后再比：问题「GMV 是什么口径」带空格，core「gmv口径」是连续片段
    q_flat = q.replace(" ", "").replace("　", "")
    for term in entry["_core_terms"]:
        t = term.lower()
        if len(t) >= 2 and (t in q_flat or t in q):
            return 1.0
    # token 兜底分：只算 2-gram/英文整词。单字 1-gram 噪音大（「的」「时」
    # 会被算成交集，关键词兜底会因此注入不相关条目——实测踩过）。
    etoks = {t for t in tokenize(entry["_text"])
             if len(t) >= 2 or not _CJK_ONLY.match(t)}
    qtoks = {t for t in tokenize(question)
             if len(t) >= 2 or not _CJK_ONLY.match(t)}
    if not etoks or not qtoks:
        return 0.0
    hit = len(etoks & qtoks)
    return min(1.0, hit / max(4.0, float(len(qtoks))))


# ---------------------------------------------------------------- RAG 语义层
def _ollama_embed(texts):
    """本地 Ollama 批量向量化（与 kb 插件同一套 KB_* 配置；独立实现避免跨插件 import）。"""
    base = _env("KB_OLLAMA_BASE", "http://127.0.0.1:11434").rstrip("/")
    model = _env("KB_EMBED_MODEL", "bge-m3")
    try:
        timeout = max(5, int(_env("KB_EMBED_TIMEOUT", "60")))
    except (TypeError, ValueError):
        timeout = 60
    out = []
    for t in texts:
        data = json.dumps({"model": model, "prompt": t},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(base + "/api/embeddings", data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raise EmbedError("Ollama HTTP %s" % e.code)
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise EmbedError("连不上本机 Ollama（%s）：%s" % (base, e))
        vec = body.get("embedding")
        if not vec or not isinstance(vec, list):
            raise EmbedError("Ollama 没返回向量（检查模型 %s）" % model)
        out.append([float(x) for x in vec])
    return out


def _cos(a, b):
    """纯 Python 余弦（1024 维 × ~20 条 ≈ 2 万次乘加，微秒级，不引 numpy）。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na ** 0.5 * nb ** 0.5)


def _cache_path(db, faq_root):
    return os.path.join(faq_root or DEFAULT_FAQ_ROOT, str(db or ""), ".vec_cache.json")


def _entry_vectors(entries, db, faq_root, embed_fn):
    """条目向量（带磁盘缓存）。缓存键 = 条目全文 sha256 + 模型名，改一条只重算一条。
    任何 Ollama 异常向上抛 EmbedError，由 lookup 统一降级。"""
    model = _env("KB_EMBED_MODEL", "bge-m3")
    path = _cache_path(db, faq_root)
    store = {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("model") == model:
            store = data.get("vecs") or {}
    except (OSError, ValueError):
        store = {}

    need = []           # [(idx, sha)]
    shas = []
    for e in entries:
        sha = hashlib.sha256((e["_text"] + "|" + model).encode("utf-8")).hexdigest()[:16]
        shas.append(sha)
        if str(store.get(e["id"], ["", []])[0]) != sha or not store.get(e["id"], ["", []])[1]:
            need.append((len(shas) - 1, sha))

    vecs = [None] * len(entries)
    for i, e in enumerate(entries):
        hit = store.get(e["id"])
        if hit and hit[0] == shas[i] and hit[1]:
            vecs[i] = hit[1]
    if need:
        texts = [entries[i]["_text"] for i, _ in need]
        fn = embed_fn or _ollama_embed
        fresh = fn(texts)
        for (i, sha), vec in zip(need, fresh):
            vecs[i] = vec
            store[entries[i]["id"]] = [sha, vec]
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"v": 1, "model": model, "vecs": store},
                          f, ensure_ascii=False)
        except OSError:
            pass                                    # 缓存写失败不影响本次结果
    return vecs


# ---------------------------------------------------------------- 主入口
_RAG_OFF_UNTIL = 0.0            # Ollama 失败后的进程级冷却（避免每次查询白等超时）


def lookup(question, db, exclude_terms=None, top_k=None, embed_fn=None,
           entries=None, faq_root=None):
    """FAQ+RAG 复合检索主入口。

    返回 {"hits": [{term, tables, formula, faq_id, via}],
          "layer": faq|rag|keyword|empty|disabled|error, "ms": int,
          "detail": [{id, q, score, via}]}（detail 供 trace/调试）。
    embed_fn(texts)->[[float]] 可注入（测试 fake）；None 用本地 Ollama。
    """
    global _RAG_OFF_UNTIL
    t0 = time.time()
    if not enabled():
        return {"hits": [], "layer": "disabled", "ms": 0, "detail": []}
    entries = entries if entries is not None else load_entries(db, faq_root)
    if not entries:
        return {"hits": [], "layer": "empty", "ms": _ms(t0), "detail": []}
    k = top_k or _topk()
    excl = {str(t) for t in (exclude_terms or [])}
    rag_error = None

    scored = [(_faq_score(question, e), i, e) for i, e in enumerate(entries)]
    faq_hits = sorted([s for s in scored if s[0] >= 1.0], key=lambda x: -x[0])
    picked = faq_hits[:k]
    layer = "faq" if picked else ""
    chosen = {id(e) for _, _, e in picked}

    # FAQ 命中但名额未满 → RAG 补足剩余名额。典型：「最近3天的销售额」FAQ 命中
    # 「销售额」，时间基准条目变体只有「最近7天/30天」命中不了——靠语义补上，
    # 口径 + 防错一起注入才完整（否则模型用 CURRENT_DATE 过滤返回 0 行）。
    need = k - len(picked)
    if need > 0 and rag_enabled() and time.time() >= _RAG_OFF_UNTIL:
        try:
            vecs = _entry_vectors(entries, db, faq_root, embed_fn)
            qv = (embed_fn or _ollama_embed)([question])[0]
            rag = []
            for (s, i, e) in scored:
                if id(e) in chosen:
                    continue
                c = _cos(qv, vecs[i] or [])
                if c >= RAG_MIN_SCORE:
                    rag.append((c, i, e))
            rag = sorted(rag, key=lambda x: -x[0])[:need]
            if rag:
                picked += rag
                chosen |= {id(e) for _, _, e in rag}
                layer = "faq+rag" if layer == "faq" else "rag"
        except EmbedError as err:
            _RAG_OFF_UNTIL = time.time() + RAG_COOLDOWN_S
            rag_error = str(err)[:120]
        except Exception:                       # noqa: BLE001  任何异常都降级不阻塞
            _RAG_OFF_UNTIL = time.time() + RAG_COOLDOWN_S
            rag_error = "unexpected"

    need = k - len(picked)
    if need > 0:                                # RAG 不可用/未补足 → 关键词兜底
        kw = sorted([s for s in scored
                     if id(s[2]) not in chosen and s[0] >= KEYWORD_FALLBACK_MIN],
                    key=lambda x: -x[0])[:need]
        if kw:
            picked += kw
            layer = (layer + "+kw") if layer else "kw"

    hits, detail = [], []
    for score, _i, e in picked:
        term = e["question"].rstrip("？?。 ")
        # glossary 去重用双向子串：glossary term「销售额」vs FAQ term「销售额怎么算」
        # 不是全等，但语义重复——任一方包含另一方（≥2 字）即视为重复。
        if any((t in term or term in t) for t in excl if len(t) >= 2):
            continue
        formula = e["answer"] + ((" 注意：" + e["ban"]) if e["ban"] else "")
        hits.append({"term": term,
                     "tables": list(e["tables"]),
                     "formula": formula[:FORMULA_MAX],
                     "faq_id": e["id"],
                     "via": layer})
        detail.append({"id": e["id"], "q": e["question"],
                       "score": round(score, 3), "via": layer})
    if not hits:
        layer = "none"
    return {"hits": hits, "layer": layer, "ms": _ms(t0), "detail": detail,
            "rag_error": rag_error}


def _ms(t0):
    return int((time.time() - t0) * 1000)
