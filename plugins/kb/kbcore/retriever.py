# -*- coding: utf-8 -*-
"""检索器：混合打分（向量 + 关键词），父子两层归并，带引用溯源。

打分（对标开源：pgvector 混合检索的轻量版，数据规模小就不上向量库）：
    向量分  chunk 有 embedding 时，问题向量与子段向量余弦相似度 → [0,1]
    关键词分  问题分词（中文 1/2-gram + 英文整词）在子段的命中率 → [0,1]
    融合    有向量：0.7*向量 + 0.3*关键词；无向量（未嵌入）→ 纯关键词
    归并    子段得分 → 按 (doc, seq) 父段取最高分子段 → Top-k 父段

引用溯源（对标文档方案 8 / RAGFlow）：每条命中带
    ref = "kb:<doc_id>:<chunk_id>"，snippet 为最高分子段原文，
    上层总结时必须把 ref 一起带回，用户可核查出处。
"""
import math
import os
import re

try:
    import numpy as np
except ImportError:            # numpy 在 requirements 里；万一缺失退化为纯关键词
    np = None

# 中文 1-gram + 2-gram，英文/数字整词（与 nl2s selector 同思路，独立实现
# 避免插件间反向 import）
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9_]+")


def tokenize(text):
    text = (text or "").lower()
    toks = []
    for m in _TOKEN_RE.finditer(text):
        w = m.group(0)
        if re.match(r"^[\u4e00-\u9fff]+$", w):
            toks.extend(list(w))
            toks.extend(w[i:i + 2] for i in range(len(w) - 1))
        else:
            toks.append(w)
    return toks


# 内容词证据：中文 2-gram（去掉“公司/员工/制度/规定”这类泛化词）。
# 为什么：关键词层原先用 1-gram 命中率，「公司迟到几分钟」和差旅制度
# 只共享“公司/分”等泛化字，也会得到 0.4 分并把 4 条无关内容返回。
_CONTENT_STOP = frozenset((
    "公司", "员工", "我们", "你们", "他们", "请问", "应该", "没事", "什么",
    "怎么", "多少", "可以", "是否", "有关", "关于", "这个", "那个", "一下",
    "制度", "规定", "流程", "标准", "政策", "文档", "内容", "问题", "工作",
))
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
# 无内容词重叠时，只有向量非常接近才放行（语义改写兜底）。
_VEC_ONLY_MIN = float(os.environ.get("KB_VEC_ONLY_MIN") or 0.72)
_MIN_SCORE = float(os.environ.get("KB_MIN_SCORE") or 0.15)


def content_bigrams(text):
    """抽有业务含义的中文 2-gram；纯泛化词不计。"""
    out = set()
    for run in _CJK_RUN.findall(text or ""):
        for i in range(len(run) - 1):
            bg = run[i:i + 2]
            if bg not in _CONTENT_STOP:
                out.add(bg)
    return out


def _cos(a, b):
    """余弦相似度（向量已缺失时调用方不会走到这里）。"""
    va, vb = np.asarray(a, dtype="float32"), np.asarray(b, dtype="float32")
    na, nb = float(np.linalg.norm(va)), float(np.linalg.norm(vb))
    if na <= 0 or nb <= 0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def _kw_score(q_tokens, child):
    ct = set(tokenize(child))
    if not q_tokens or not ct:
        return 0.0
    hit = sum(1 for t in q_tokens if t in ct)
    return min(1.0, hit / max(1, len(set(q_tokens))))


def search(question, store, top_k=4, embed_fn=None):
    """知识库检索主入口。

    embed_fn(texts) -> [[float]] 由调用方注入（真实 = embedder.embed，
    测试 = fake），None 且库里有向量时用 embedder.embed。
    返回 [{doc_id, title, seq, chunk_id, score, parent, snippet, ref, via}]，
    已按分数降序，最多 top_k 个父段。
    """
    rows = store.all_chunks()
    if not rows:
        return []
    q_tokens = tokenize(question)
    q_bg = content_bigrams(question)
    has_vec = any(r[7] is not None for r in rows)

    q_vec = None
    if has_vec:
        if embed_fn is None:
            from . import embedder
            embed_fn = embedder.embed
        q_vec = embed_fn([question])[0]

    # 子段打分
    scored = []
    for cid, doc_id, title, seq, parent, child, heading, emb in rows:
        vec_s = 0.0
        if q_vec is not None and emb is not None:
            vec = np.frombuffer(emb, dtype="float32") if np is not None else None
            vec_s = max(0.0, _cos(q_vec, vec)) if vec is not None else 0.0
        kw_s = _kw_score(q_tokens, child)
        score = (0.7 * vec_s + 0.3 * kw_s) if (q_vec is not None and emb is not None) else kw_s
        if score <= 0:
            continue
        # 相关度门槛：必须有内容 2-gram 重叠；没有重叠时只允许高置信向量。
        # 这解决「公司迟到几分钟」把整份差旅制度当相关内容返回的问题。
        if not (q_bg & content_bigrams(child)) and vec_s < _VEC_ONLY_MIN:
            continue
        if score < _MIN_SCORE:
            continue
        scored.append((score, cid, doc_id, title, seq, parent, child,
                       "vector+keyword" if (q_vec is not None and emb is not None)
                       else "keyword"))

    if not scored:
        return []

    # 父段归并：同 (doc_id, seq) 取最高分子段
    best = {}
    for score, cid, doc_id, title, seq, parent, child, via in scored:
        key = (doc_id, seq)
        if key not in best or score > best[key][0]:
            best[key] = (score, cid, doc_id, title, seq, parent, child, via)

    ranked = sorted(best.values(), key=lambda x: -x[0])[:max(1, int(top_k))]
    return [{
        "doc_id": doc_id,
        "title": title,
        "seq": seq,
        "chunk_id": cid,
        "score": round(min(1.0, score), 4),
        "parent": parent,
        "snippet": child,
        "ref": "kb:%d:%d" % (doc_id, cid),
        "via": via,
    } for score, cid, doc_id, title, seq, parent, child, via in ranked]
