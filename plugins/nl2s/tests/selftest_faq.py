# -*- coding: utf-8 -*-
"""nl2s FAQ+RAG 复合检索自测（offline：不连 Ollama，fake embedder 注入）。

盯六件事：
  1. 解析：data/faq 真实文档条目数/字段完整；非法行忽略；
  2. FAQ 精确层：问题/变体核心子串命中；topk 截断；exclude 双向子串去重；
  3. RAG 语义层：fake 向量命中（layer=rag）；FAQ 命中名额不满时 RAG 补足
     （「销售额的时间怎么算」→ 销售额口径 + 时间基准防错一起注入）；
  4. 降级：embed 失败 → 纯关键词兜底；失败后进程级冷却（不再调 embed）；
  5. 向量缓存：同内容第二次 lookup 不重算条目向量；改一条只重算一条；
  6. 注入：hits 走 build_prompt 的 glossary 通道，prompt 含口径文本且不超硬上限。

隔离原则：所有 lookup 一律用 tmp faq_root（复制真实文档）——fake 向量绝不
写进真实 data/faq 的 .vec_cache.json，否则真实调用会命中错误向量。

跑法：
    python -m plugins.nl2s.tests.selftest_faq
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from plugins.nl2s import faq as faqmod            # noqa: E402
from plugins.nl2s import prompt_builder           # noqa: E402

CASES = []
_REAL_FAQ_DB = os.path.join(faqmod.DEFAULT_FAQ_ROOT, "excel_import")


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def _reset():
    """测试间清理模块级状态（进程缓存/冷却/环境变量）。"""
    faqmod._MTIME_CACHE["key"] = None
    faqmod._MTIME_CACHE["entries"] = []
    faqmod._RAG_OFF_UNTIL = 0.0


def _tmp_faqs():
    """tmp 目录复制真实 FAQ 文档，返回隔离的 faq_root。"""
    tmp = tempfile.mkdtemp(prefix="faq_test_")
    dst = os.path.join(tmp, "excel_import")
    os.makedirs(dst)
    if os.path.isdir(_REAL_FAQ_DB):
        for fn in os.listdir(_REAL_FAQ_DB):
            if fn.endswith(".md"):
                shutil.copy(os.path.join(_REAL_FAQ_DB, fn), dst)
    return tmp


# ---------------------------------------------------------------- 1. 解析
def t_parse():
    entries = faqmod.load_entries("excel_import")
    check("真实 FAQ 文档加载条目 ≥18", len(entries) >= 18, "实际 %d" % len(entries))
    src = {e["source"] for e in entries}
    check("三个知识文档都被加载",
          {"faq_口径.md", "faq_防错.md", "faq_字段语义.md"} <= src, str(src))
    check("每条有 id/answer/tables", all(e.get("id") and e.get("answer")
                                         and isinstance(e.get("tables"), list)
                                         for e in entries))
    check("变体核心词生成", all(len(e["_core_terms"]) >= 1 for e in entries))
    check("触发核心剥疑问词（客单价怎么算→客单价）",
          any(e["question"].startswith("客单价")
              and "客单价" in e["_core_terms"] for e in entries),
          str([e["_core_terms"][0] for e in entries[:3]]))

    bad = "# 说明\n这是散文没有条目\n### Q: 孤儿条目没有字段行"
    es = faqmod._parse_md(bad)
    check("散文不产生条目/孤儿条目可解析但字段为空",
          len(es) == 1 and es[0]["answer"] == "", str(len(es)))

    check("load_entries 目录不存在返回空", faqmod.load_entries("no_such_db") == [])


# ---------------------------------------------------------------- 2. FAQ 精确层
def t_faq_layer():
    _reset()
    tmp = _tmp_faqs()
    try:
        r = faqmod.lookup("客单价怎么算", "excel_import", faq_root=tmp)
        check("问题直击命中客单价",
              r["layer"].startswith("faq") and any("客单价" in h["term"] for h in r["hits"]),
              "%s %s" % (r["layer"], [h["term"] for h in r["hits"]]))
        check("formula 含口径与禁用",
              any("SUM(paid_amount)" in h["formula"] and "customer_id" in h["formula"]
                  for h in r["hits"] if "客单价" in h["term"]),
              str([h["formula"][:60] for h in r["hits"]]))

        r0 = faqmod.lookup("各城市客单价", "excel_import", faq_root=tmp)
        check("裸词问法「各城市客单价」也命中",
              any("客单价" in h["term"] for h in r0["hits"]),
              str([h["term"] for h in r0["hits"]]))

        r2 = faqmod.lookup("平均订单金额是多少", "excel_import", faq_root=tmp)
        check("变体「平均订单金额」命中客单价",
              any("客单价" in h["term"] for h in r2["hits"]),
              str([h["term"] for h in r2["hits"]]))

        r3 = faqmod.lookup("销售额怎么算", "excel_import",
                           exclude_terms=["销售额"], faq_root=tmp)
        check("exclude 双向子串去重（销售额条目被排除）",
              all("销售额" not in h["term"] for h in r3["hits"]),
              str([h["term"] for h in r3["hits"]]))

        r4 = faqmod.lookup("GMV 是什么口径", "excel_import", top_k=1, faq_root=tmp)
        check("top_k=1 只返回 1 条", len(r4["hits"]) <= 1, str(len(r4["hits"])))
        check("formula 截断 ≤FORMULA_MAX",
              all(len(h["formula"]) <= faqmod.FORMULA_MAX for h in r4["hits"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        _reset()


# ---------------------------------------------------------------- 3. RAG 语义层
def fake_embed(texts):
    """语义簇 one-hot 的可控 fake 向量（5 维）。
    时间/金额双语义混合文本按权重区分（0.8/0.5），保证「销售额的时间怎么算」
    与时间条目的余弦（0.85）高于与金额条目的（0.53<阈值被淘汰）——否则并列
    不稳定，补足逻辑测不准。"""
    _TIME = ("时间", "最近", "日期", "基准", "上月")
    _MONEY = ("paid", "金额", "销售额", "客单价", "gmv", "line", "收入")
    out = []
    for t in texts:
        low = t.lower()
        v = [0.0] * 5
        is_time = any(k in low for k in _TIME)
        is_money = any(k in low for k in _MONEY)
        if is_time and is_money:
            v[0], v[2] = 0.8, 0.5
        elif is_time:
            v[0] = 1.0
        elif is_money:
            v[2] = 1.0
        elif "状态" in low or "completed" in low:
            v[1] = 1.0
        elif "分类" in low:
            v[3] = 1.0
        elif "渠道" in low:
            v[4] = 1.0
        out.append(v)
    return out


def t_rag_layer():
    _reset()
    tmp = _tmp_faqs()
    try:
        # FAQ 完全不命中 → RAG 兜底
        r = faqmod.lookup("时间相关的知识", "excel_import",
                          embed_fn=fake_embed, faq_root=tmp)
        check("FAQ 不中时 RAG 命中时间条目",
              r["layer"].startswith("rag") and any("时间" in h["term"] for h in r["hits"]),
              "%s %s" % (r["layer"], [h["term"] for h in r["hits"]]))

        # FAQ 命中 1 条 + RAG 补足 1 条（口径 + 防错一起注入的关键场景）
        _reset()
        r2 = faqmod.lookup("销售额的时间怎么算", "excel_import",
                           embed_fn=fake_embed, faq_root=tmp)
        terms = [h["term"] for h in r2["hits"]]
        check("「销售额的时间怎么算」FAQ 命中销售额口径",
              any("销售额" in t for t in terms), "%s %s" % (r2["layer"], terms))
        check("RAG 补足时间基准条目",
              r2["layer"] == "faq+rag" and any("时间" in t for t in terms),
              "%s %s" % (r2["layer"], terms))

        # 语义不相关 → RAG 不硬凑
        _reset()
        r3 = faqmod.lookup("天气怎么样", "excel_import",
                           embed_fn=fake_embed, faq_root=tmp)
        check("无关问题不硬凑（layer=none/kw）",
              r3["layer"] in ("none", "kw") and (r3["layer"] == "none"
                                                 or all("天气" not in h["term"]
                                                        for h in r3["hits"])),
              r3["layer"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        _reset()


# ---------------------------------------------------------------- 4. 降级与冷却
def t_fallback():
    _reset()
    tmp = _tmp_faqs()
    calls = {"n": 0}

    def boom(texts):
        calls["n"] += len(texts)
        raise faqmod.EmbedError("连不上本机 Ollama")

    try:
        n_entries = len(faqmod.load_entries("excel_import", faq_root=tmp))
        r = faqmod.lookup("时间相关的知识", "excel_import",
                          embed_fn=boom, faq_root=tmp)
        check("embed 失败降级不抛异常", r["layer"] in ("kw", "none", "keyword"),
              r["layer"])
        check("rag_error 透出给 trace", bool(r.get("rag_error")),
              str(r.get("rag_error")))
        check("首次 RAG 尝试消耗全部条目向量", calls["n"] == n_entries,
              "embed 共 %d / 条目 %d" % (calls["n"], n_entries))

        faqmod.lookup("时间相关的知识", "excel_import",
                      embed_fn=boom, faq_root=tmp)
        check("冷却期内第二次不再调 embed", calls["n"] == n_entries,
              "累计 %d" % calls["n"])

        r3 = faqmod.lookup("客单价怎么算", "excel_import",
                           embed_fn=boom, faq_root=tmp)
        check("RAG 挂掉不影响 FAQ 精确层",
              r3["layer"].startswith("faq")
              and any("客单价" in h["term"] for h in r3["hits"]),
              "%s %s" % (r3["layer"], [h["term"] for h in r3["hits"]]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        _reset()


# ---------------------------------------------------------------- 5. 向量缓存
def t_vec_cache():
    _reset()
    tmp = tempfile.mkdtemp(prefix="faq_test_")
    try:
        dbdir = os.path.join(tmp, "excel_import")
        os.makedirs(dbdir)
        with open(os.path.join(dbdir, "a.md"), "w", encoding="utf-8") as f:
            f.write("### Q: 时间条目\n变体: 最近7天\n表: t1\n答: 相对时间基于数据最新时间。\n")
        with open(os.path.join(dbdir, "b.md"), "w", encoding="utf-8") as f:
            f.write("### Q: 金额条目\n变体: 销售额\n表: t2\n答: 金额用实付字段。\n")

        calls = {"n": 0}

        def counting_embed(texts):
            calls["n"] += len(texts)
            return fake_embed(texts)

        faqmod.lookup("时间相关的知识", "excel_import",
                      embed_fn=counting_embed, faq_root=tmp)
        first = calls["n"]
        check("首次：条目向量 + 问题向量", first == 3, "embed 共 %d 条" % first)

        faqmod.lookup("时间相关的知识", "excel_import",
                      embed_fn=counting_embed, faq_root=tmp)
        check("第二次命中缓存只算问题向量", calls["n"] == first + 1,
              "累计 %d" % calls["n"])

        with open(os.path.join(dbdir, "a.md"), "w", encoding="utf-8") as f:
            f.write("### Q: 时间条目改\n变体: 最近7天\n表: t1\n答: 相对时间基于数据最新时间往前推。\n")
        faqmod._MTIME_CACHE["key"] = None
        faqmod.lookup("时间相关的知识", "excel_import",
                      embed_fn=counting_embed, faq_root=tmp)
        check("改一条只重算一条 + 问题向量", calls["n"] == first + 1 + 2,
              "累计 %d" % calls["n"])

        check("缓存文件已落盘", os.path.exists(os.path.join(dbdir, ".vec_cache.json")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        _reset()


# ---------------------------------------------------------------- 6. 注入与开关
def t_inject_and_switch():
    _reset()
    tmp = _tmp_faqs()
    try:
        r = faqmod.lookup("销售额的时间怎么算", "excel_import",
                          embed_fn=fake_embed, faq_root=tmp)
        hits = r["hits"]
        check("lookup 产出 glossary 兼容字段",
              all(set(h) >= {"term", "tables", "formula"} for h in hits),
              str(hits)[:120])

        catalog = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))), "data", "catalog")
        pairs = [("04_fact_order", ""), ("05_fact_order_item", "")]
        prompt, meta = prompt_builder.build_prompt(
            "销售额的时间怎么算", pairs, catalog_dir=catalog, db="excel_import",
            max_rows=100, glossary_hits=hits, join_hints=[])
        check("注入后 prompt 含口径文本",
              "实付" in prompt or "数据最新时间" in prompt, prompt[-300:])
        # 上限取自 prompt_builder（2026-11-22 已从 2000 放宽到 6000：
        # 云端 deepseek-flash 上下文足够；2000 反而把 paid_amount 字段挤掉，
        # 导致模型看不见列而编造）。这里断言"不超当前硬上限且留有余量"，
        # 不再硬编码 2000，避免下次调参又假失败。
        cap = prompt_builder.MAX_PROMPT_CHARS
        check("注入后 prompt 不超硬上限（%d）" % cap,
              meta["prompt_chars"] <= cap, str(meta["prompt_chars"]))
        check("主表主键字段未被口径挤掉", "order_id" in prompt,
              prompt[:400])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        _reset()

    os.environ["NL2S_FAQ"] = "0"
    try:
        r2 = faqmod.lookup("客单价怎么算", "excel_import")
        check("NL2S_FAQ=0 总开关关闭", r2["layer"] == "disabled" and r2["hits"] == [])
    finally:
        os.environ.pop("NL2S_FAQ", None)
    _reset()


def main():
    try:                        # cp1252 控制台直接跑时不崩（与 server.py 同款修复）
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    t_parse()
    t_faq_layer()
    t_rag_layer()
    t_fallback()
    t_vec_cache()
    t_inject_and_switch()
    failed = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print(("PASS  " if ok else "FAIL  ") + name + (("  | " + detail) if (detail and not ok) else ""))
    print("\n%d/%d 通过" % (len(CASES) - len(failed), len(CASES)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
