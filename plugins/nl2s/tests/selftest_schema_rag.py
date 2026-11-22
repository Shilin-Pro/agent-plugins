# -*- coding: utf-8 -*-
"""schema_rag 离线自测：生成 → lint → 入库 → 检索 → prompt 注入全链路。

全离线：fake embedder 注入，不依赖 Ollama；临时 kb.sqlite 不碰真实库。
运行：python -m plugins.nl2s.tests.selftest_schema_rag
"""
import os
import sys
import tempfile

from plugins.nl2s import schema_rag as sr
from plugins.kb.kbcore import kbstore

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%s %s %s" % ("[OK]" if cond else "[FAIL]", name, detail))


def fake_embed(ts, dim=8):
    """确定性假向量：按文本里出现的字符哈希投影，保证相似文本相近。"""
    out = []
    for t in ts:
        v = [0.0] * dim
        for ch in (t or "")[:200]:
            v[ord(ch) % dim] += 1.0
        norm = sum(x * x for x in v) ** 0.5 or 1.0
        out.append([x / norm for x in v])
    return out


def main():
    # 1. 生成：真实 catalog 走一遍，文档数 > 0
    docs = sr.generate_db_docs("excel_import")
    check("生成文档", len(docs) >= 8, "docs=%d" % len(docs))
    check("排除非表文档", not any("_prompt" in t for t, _ in docs))

    # 2. lint：零编造
    bad = []
    for title, text in docs:
        bad += ["%s:%s" % (title, p) for p in sr.lint_doc(text, "excel_import")]
    check("零编造引用", not bad, str(bad[:3]))

    # 3. 六段齐全
    order = [x for x in docs if "04_fact_order" in x[0]]
    check("订单表文档存在", bool(order))
    if order:
        segs = ["【表名】", "【业务描述】", "【字段说明】", "【业务规则】",
                "【表间关联】", "【核心红线】", "【常用查询示例】"]
        check("六段齐全", all(s in order[0][1] for s in segs))
        check("主键解析正确", "主键 `order_id`" in order[0][1]
              and "主键 `主键" not in order[0][1])
        check("口径从semantics来",
              "`paid` = completed/paid/refunded/shipped" in order[0][1])

    # 3b. 相邻块重叠：块间必须有重复内容，否则红线正反例会被切开
    chunks = sr.chunk_overlap(order[0][1], overlap=160)
    check("切块有重叠", len(chunks) > 1 and any(
        chunks[i]["parent"][:40] in chunks[i - 1]["parent"]
        for i in range(1, len(chunks))), "blocks=%d" % len(chunks))

    # 4. 入库 + 幂等：同一批入库两次，第二次全跳过
    td = tempfile.mkdtemp()
    try:
        store = kbstore.KBStore(os.path.join(td, "kb.sqlite"))
        st1 = sr.ingest("excel_import", store, fake_embed, docs=docs)
        st2 = sr.ingest("excel_import", store, fake_embed, docs=docs)
        check("入库有chunk", st1["chunks"] > 0, str(st1))
        check("重复入库幂等", st2["docs"] == 0 and st2["skipped"] == len(docs),
              str(st2))
        stats = store.stats()
        check("向量落库", stats["embedded"] == stats["chunks"], str(stats))

        # 5. 检索：问「订单金额口径」应命中订单表文档
        hits = sr.retrieve("销售额的口径是什么", store, top_k=3,
                           embed_fn=lambda ts: fake_embed(ts))
        check("检索有结果", bool(hits), "hits=%d" % len(hits))
        check("命中转glossary格式",
              all(set(("term", "tables", "formula")) <= set(h) for h in hits))

        # 6. 注入 prompt：走现成 build_prompt 不报错且不爆预算
        from plugins.nl2s import prompt_builder as pb
        md = sr._read(os.path.join(sr._roots()[0], "excel_import",
                                   "04_fact_order.md"))
        prompt, meta = pb.build_prompt(
            "销售额的口径是什么", [("04_fact_order", md)],
            db="excel_import", glossary_hits=hits)
        check("prompt在预算内", meta["prompt_chars"] <= pb.MAX_PROMPT_CHARS,
              "%d/%d" % (meta["prompt_chars"], pb.MAX_PROMPT_CHARS))
        check("检索内容真进prompt",
              any(h["term"] in prompt for h in hits) if hits else True)
        store.close()   # Windows 上必须关连接，否则临时目录删不掉
    finally:
        import shutil
        shutil.rmtree(td, ignore_errors=True)

    print("\n通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
