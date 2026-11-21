# -*- coding: utf-8 -*-
"""父子分段切分器（borrowed：Dify 实验台验证过的「切分 > rerank」结论）。

为什么父子两层：
  子段短（~300 字）→ 向量匹配准（短文本语义集中）；
  父段完整（~1200 字）→ 命中后喂给 LLM 的是完整上下文，答案不会断章取义。
  实验台实测：父子分段的召回率 100%、MRR 0.6958（20 题），机制有效。

纯 Python 实现，不引解析库。首版支持三种格式：
  md  —— 按 Markdown 标题（# ~ ######）切大节，节内按空行段落打包；
  txt —— 按空行段落打包；
  csv —— 首行表头保留，父段按行打包，子段 = 表头 + 单行（每行都能独立命中）。
"""
import re

PARENT_MAX = 1200        # 父段目标长度（字符）
CHILD_MAX = 300          # 子段上限（字符）
_MD_HEAD_RX = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_CSV_ROW_CAP = 20        # csv：每个父段最多打包的行数


def _split_sentences(block):
    """按中英文句读 + 换行切句，保留分隔符。"""
    parts = re.split(r"(?<=[。！？!?；;\n])", block)
    return [p for p in (s.strip() for s in parts) if p]


def _pack(paras, max_len=PARENT_MAX):
    """把段落列表贪心打包成 ≤max_len 的块（不打断段落）。"""
    blocks, cur = [], ""
    for p in paras:
        p = p.strip()
        if not p:
            continue
        # 超长单段落本身也要切（否则一个 5000 字段落就是一个巨块）
        pieces = [p] if len(p) <= max_len else _hard_split(p, max_len)
        for piece in pieces:
            if cur and len(cur) + len(piece) + 1 > max_len:
                blocks.append(cur)
                cur = piece
            else:
                cur = (cur + "\n" + piece) if cur else piece
    if cur:
        blocks.append(cur)
    return blocks


def _hard_split(text, max_len):
    """单段落超长时按句子硬切。"""
    out, cur = [], ""
    for s in _split_sentences(text):
        if cur and len(cur) + len(s) > max_len:
            out.append(cur)
            cur = s
        else:
            cur += s
    if cur:
        out.append(cur)
    return out


def _children(block, max_len=CHILD_MAX):
    """父段 → 子段：按句子打包到 ≤max_len。"""
    return _pack(_split_sentences(block), max_len)


def _chunk_md(text):
    """Markdown：标题行分节；节名作为每段的路径前缀。"""
    sections, cur_title, cur_lines = [], "", []
    for line in text.splitlines():
        m = _MD_HEAD_RX.match(line)
        if m:
            if any(l.strip() for l in cur_lines):
                sections.append((cur_title, "\n".join(cur_lines)))
            cur_title = m.group(2).strip()
            cur_lines = []
        else:
            cur_lines.append(line)
    if any(l.strip() for l in cur_lines):
        sections.append((cur_title, "\n".join(cur_lines)))
    if not sections:                      # 没有标题的伪 md → 按 txt 处理
        return _chunk_plain(text)

    out = []
    for title, body in sections:
        paras = [p for p in re.split(r"\n\s*\n", body) if p.strip()]
        for block in _pack(paras):
            head = ("【%s】" % title) if title else ""
            parent = (head + block)[:PARENT_MAX + 100]
            out.append({"parent": parent,
                        "children": _children(parent),
                        "heading": title})
    return out


def _chunk_plain(text):
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    out = []
    for block in _pack(paras):
        out.append({"parent": block,
                    "children": _children(block),
                    "heading": ""})
    return out


def _chunk_csv(text):
    """csv：首行表头拼进每个子段；父段按 _CSV_ROW_CAP 行打包。"""
    lines = [l for l in text.splitlines() if l.strip()]
    if not lines:
        return []
    header, rows = lines[0], lines[1:]
    out = []
    for i in range(0, len(rows), _CSV_ROW_CAP):
        pack = rows[i:i + _CSV_ROW_CAP]
        parent = "【表头】%s\n%s" % (header, "\n".join(pack))
        children = ["%s | %s" % (header, r) for r in pack]
        out.append({"parent": parent[:PARENT_MAX + 100],
                    "children": [c[:CHILD_MAX] for c in children],
                    "heading": ""})
    return out


def chunk_document(text, fmt):
    """文档文本 → [{"parent", "children", "heading"}]，fmt ∈ md|txt|csv。"""
    fmt = (fmt or "txt").lower()
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    if fmt == "md":
        return _chunk_md(text)
    if fmt == "csv":
        return _chunk_csv(text)
    return _chunk_plain(text)
