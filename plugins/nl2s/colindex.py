# -*- coding: utf-8 -*-
"""catalog 单表文档的父子分段：表级父段 + 字段级子段。

为什么要有这一层
----------------
改之前 prompt 里只有两种粒度：

    full    整张表 .md 原样塞（放不下就下一档）
    compact 丢掉「取值」列、压缩格式（还是整表）

真正的瓶颈不是"表格太大"，而是**相关信息密度太低**：一张 20 列的表，
问题只用到 3 列（时间、状态、金额），剩下 17 列仍然占着预算，
于是要么挤掉辅助表，要么把「取值」截断——而枚举值恰恰是正确性的关键
（模型把 pay_channel='alipay' 写成 '支付宝'，SQL 能跑、结果恒为 0）。

这一层把表文档切成：
    父段 = 表名/行数/主键/外键 + 「全部字段」的名字清单
    子段 = 每个字段一块（名字 类型 说明 [取值]）

检索时按问题给字段块打分，只把**相关字段的完整块**放进 prompt，
其余字段只留名字。这样：
  - 不会因为看不见字段名而编造列（父段兜底）
  - 相关字段能带上完整枚举值（子段保真）
  - 同样预算下能多留一张 JOIN 表

与 RAG 父子分段是同一个思路：**匹配用细粒度，生成用粗粒度**。
这里反过来用：细粒度（字段）决定"给什么"，粗粒度（表）保证"知道有什么"。

设计约束
--------
- 纯 Python，零 LLM，零外部依赖；单表解析 <1ms（带 mtime 缓存）
- 解析失败/格式不认识时**原样返回**，绝不让 prompt 变空
- 必须字段永不被裁：主键、外键、问题里点名的字段、时间类字段（问时间时）
"""
import os
import re

try:
    from . import selector
except ImportError:  # 允许单文件调试
    import selector  # type: ignore

# 字段名：ASCII 标识符或中文（catalog 里两种都可能出现）
_COL_RE = re.compile(r"^\|\s*([A-Za-z0-9_\u4e00-\u9fff]+)\s*\|\s*([^|]*)\|\s*([^|]*)\|\s*([^|]*)\|")
_HEAD_RE = re.compile(r"^##\s*([^\s（(]+)\s*[（(]\s*([\d,]+)\s*行\s*[）)]")
_PK_RE = re.compile(r"^主键\s+([A-Za-z0-9_\u4e00-\u9fff]+)")
_FK_RE = re.compile(r"^外键\s+(.+)$")
_FK_ITEM_RE = re.compile(r"([A-Za-z0-9_\u4e00-\u9fff]+)\s*→\s*([A-Za-z0-9_\u4e00-\u9fff]+)")

# 问时间时，时间列必须在场（否则模型会把 order_time 写成 create_time）
_TIME_WORDS = ("月", "年", "日", "天", "最近", "近", "本周", "上周", "季度",
               "今天", "昨天", "同期", "时间", "趋势")
_TIME_TYPES = ("DATE", "DATETIME", "TIMESTAMP", "TIME")

# 单列取值最多保留多少字符（与 prompt_builder._ENUM_KEEP 同一口径）
ENUM_KEEP = 44

_CACHE = {}
_CACHE_MAX = 512


class Column(object):
    __slots__ = ("name", "type", "desc", "values")

    def __init__(self, name, type_, desc, values):
        self.name = name
        self.type = (type_ or "").strip()
        self.desc = (desc or "").strip()
        self.values = (values or "").strip()

    def is_time(self):
        return self.type.upper() in _TIME_TYPES

    def text(self):
        return " ".join(x for x in (self.name, self.type, self.desc, self.values) if x)

    def render(self, with_values=True, enum_keep=ENUM_KEEP):
        parts = [self.name, self.type or "?"]
        if self.desc:
            parts.append(self.desc)
        line = " ".join(parts)
        if with_values and self.values:
            v = self.values
            if len(v) > enum_keep:
                v = v[:enum_keep] + "…"
            line += " [%s]" % v
        return line


class TableDoc(object):
    """一张表的父段 + 子段。"""

    __slots__ = ("name", "rows", "pk", "fks", "columns", "trailing", "raw",
                 "_bm25", "_by_name")

    def __init__(self, md):
        self.raw = md or ""
        self.name, self.rows, self.pk, self.fks = "", 0, "", []
        self.columns = []
        self.trailing = []
        self._bm25 = None
        self._by_name = {}
        self._parse()

    # ---------- 解析 ----------
    def _parse(self):
        lines = self.raw.splitlines()
        in_table = False
        for raw in lines:
            s = raw.strip()
            if not s:
                continue
            if s.startswith("##") and not self.name:
                m = _HEAD_RE.match(s)
                if m:
                    self.name = m.group(1)
                    self.rows = int(m.group(2).replace(",", ""))
                continue
            m = _PK_RE.match(s)
            if m and not self.pk:
                self.pk = m.group(1)
                continue
            m = _FK_RE.match(s)
            if m and not self.fks:
                self.fks = _FK_ITEM_RE.findall(m.group(1))
                continue
            if s.startswith("|"):
                cells_head = [c.strip() for c in s.strip("|").split("|")]
                if cells_head and cells_head[0] == "字段":
                    in_table = True
                    continue
                if set(s) <= set("|-: "):
                    continue
                m = _COL_RE.match(s)
                if m and in_table:
                    name = m.group(1)
                    if name == "字段":
                        continue
                    self.columns.append(Column(name, m.group(2), m.group(3), m.group(4)))
                continue
            if self.columns:
                # 表格之后的补充说明（业务规则等），原样保留
                self.trailing.append(s)

    # ---------- 渲染 ----------
    def parent_line(self, with_names=True):
        """父段：表级事实 + 全部字段名（防止模型编造列）。

        with_names=False 用于辅助表：4 张表时，"全部字段"清单每张 150~200 字，
        光清单就吃掉 600+ 预算。辅助表只需要 JOIN 键和被问到的维度，
        这些由 must_columns + BM25 保证，清单可以省。
        """
        head = "## %s（%d 行）" % (self.name or "?", self.rows)
        meta = []
        if self.pk:
            meta.append("主键 %s" % self.pk)
        if self.fks:
            meta.append("外键 " + "；".join("%s→%s" % (a, b) for a, b in self.fks))
        out = [head] + meta
        if with_names and self.columns:
            out.append("全部字段：" + "、".join(c.name for c in self.columns))
        return "\n".join(out)

    def render_for_budget(self, question, room, enum_keep=ENUM_KEEP,
                          with_names=True):
        """在 room 字符内渲染：父段必给，子段按相关度给。

        返回 (文本, 完整给出的字段块数)——块数用于观测"切分到底生效没有"。
        """
        if not self.columns:
            return self.raw, 0
        parent = self.parent_line(with_names=with_names)
        if len(parent) >= room:
            return parent[:max(room - 1, 0)] + "…", 0

        sep = "\n重点字段：\n"
        blocks, used = [], len(parent) + len(sep)
        for c in self.rank(question):
            line = c.render(enum_keep=enum_keep)
            if used + len(line) + 1 > room:
                # 放不下完整块：至少给名字（父段里已有），不硬塞半行
                continue
            blocks.append(line)
            used += len(line) + 1
        if not blocks:
            return parent, 0
        text = parent + sep + "\n".join(blocks)
        if len(text) > room:      # 兜底：预算由调用方分配，绝不能超
            text = text[:max(room - 1, 0)] + "…"
        return text, len(blocks)

    # ---------- 排序 ----------
    def rank(self, question):
        """字段相关度排序：必选 -> 点名 -> 时间 -> BM25。"""
        if not self.columns:
            return []
        must = set(self.must_columns(question))
        ql = (question or "").lower()
        scored = []
        for i, c in enumerate(self.columns):
            score = 0.0
            if c.name in must:
                score += 1000.0
            if c.name.lower() in ql:
                score += 100.0
            if c.desc and c.desc.lower() in ql:
                score += 20.0
            scored.append([score, i, c])
        # BM25 只对有文本的列算，异常时降级为 0（绝不能因为排序崩掉）
        try:
            bm = self._bm25_index()
            for row in scored:
                row[0] += bm.score(question, row[1])
        except Exception:  # noqa: BLE001
            pass
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [c for _s, _i, c in scored]

    def must_columns(self, question):
        """必须出现的字段：主键、外键、问题点名、问时间时的时间列。

        这些一旦被裁，代价不是"少点信息"，而是 1054 或 JOIN 编造，
        所以从"评分排序"里独立出来，不受预算影响。

        中文问题里通常不会出现英文列名（问"渠道"不会写 channel），
        所以还要按 **字段说明** 反查——但只认短说明（≤6 字），
        否则"订单 ID"这种会在一堆问题里命中，把预算吃光。
        """
        out = []
        if self.pk:
            out.append(self.pk)
        out.extend(col for col, _parent in self.fks)
        if any(w in (question or "") for w in _TIME_WORDS):
            times = [c.name for c in self.columns if c.is_time()]
            out.extend(times[:2])
        ql = (question or "").lower()
        for c in self.columns:
            if c.name and c.name.lower() in ql:
                out.append(c.name)
                continue
            d = (c.desc or "").strip()
            if d and len(d) <= 6 and d.lower() in ql:
                out.append(c.name)
        if any(w in (question or "") for w in _TIME_WORDS):
            times = [c.name for c in self.columns if c.is_time()]
            out.extend(times[:2])
        # 去重保序，并设上限：must 太多等于没聚焦，仍会挤掉别的表
        seen, uniq = set(), []
        for n in out:
            if n and n not in seen:
                seen.add(n)
                uniq.append(n)
        return uniq[:12]

    def _bm25_index(self):
        if self._bm25 is None:
            self._bm25 = selector.BM25Okapi([c.text() for c in self.columns])
        return self._bm25


# ---------------------------------------------------------------- 加载
def _cache_key(path):
    try:
        st = os.stat(path)
        return (os.path.abspath(path), int(st.st_mtime), st.st_size)
    except OSError:
        return None


def load_doc(catalog_dir, db, table):
    """读单表 .md 并解析。文件不存在返回 None。带 mtime 缓存。"""
    if not catalog_dir or not db or not table:
        return None
    path = os.path.join(catalog_dir, db, table + ".md")
    key = _cache_key(path)
    if key is None:
        return None
    doc = _CACHE.get(key)
    if doc is not None:
        return doc
    try:
        with open(path, encoding="utf-8") as f:
            md = f.read().strip()
    except OSError:
        return None
    doc = TableDoc(md)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = doc
    return doc


_MD_CACHE = {}


def parse_md(md):
    """解析内存中的 md 文本（prompt_builder 已经拿到原文时用）。

    按 (长度, hash) 缓存：同一批表在一次会话里会被反复拼装，
    重复解析没有意义；hash 碰撞最坏只是拿到另一份文档，
    因此 key 里带上长度，冲突概率可忽略。
    """
    key = (len(md or ""), hash(md or ""))
    doc = _MD_CACHE.get(key)
    if doc is None:
        doc = TableDoc(md)
        if len(_MD_CACHE) >= _CACHE_MAX:
            _MD_CACHE.clear()
        _MD_CACHE[key] = doc
    return doc


def clear_cache():
    _CACHE.clear()
    _MD_CACHE.clear()


def column_names(catalog_dir, db, table):
    doc = load_doc(catalog_dir, db, table)
    return [c.name for c in doc.columns] if doc else []
