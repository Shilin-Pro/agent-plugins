# -*- coding: utf-8 -*-
"""kb 插件自测（offline：不连 Ollama、不碰真实 data/kb 库）。

盯四件事：
  1. 切分：md 标题分节 / 父段打包上限 / 子段上限 / csv 表头保留；
  2. 存储：临时 SQLite 的文档/分块 CRUD 与内容哈希幂等；
  3. 检索：混合打分排序正确、无向量退化纯关键词、父段归并取最优子段；
  4. 契约：ingest 校验路径边界与重复导入幂等；search 返回引用；注入
     fake embedder 全离线。

跑法：
    python -m plugins.kb.tests.selftest_kb
"""
import os
import shutil
import struct
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from plugins.kb import plugin as kbplugin  # noqa: E402
from plugins.kb.kbcore import chunker, retriever  # noqa: E402
from plugins.kb.kbcore.kbstore import KBStore  # noqa: E402

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def _vec(values):
    return struct.pack("%df" % len(values), *values)


# ---------------------------------------------------------------- 1. 切分
def t_chunker():
    md = ("# 员工手册\n\n## 报销流程\n\n第一步提交发票。\n第二步主管审批。\n\n"
          "## 考勤制度\n\n迟到三次算旷工。")
    blocks = chunker.chunk_document(md, "md")
    check("md 按标题切节", len(blocks) == 2, str([b["heading"] for b in blocks]))
    check("节名进父段前缀", all(b["heading"] in b["parent"] for b in blocks),
          str([b["parent"][:20] for b in blocks]))
    check("子段非空且 ≤300", all(0 < len(c) <= chunker.CHILD_MAX
                                 for b in blocks for c in b["children"]))

    long_txt = "\n\n".join("第 %d 段内容。" % i + "x" * 260 for i in range(8))
    blocks2 = chunker.chunk_document(long_txt, "txt")
    check("txt 长文档打包成多父段", len(blocks2) >= 2, str(len(blocks2)))
    check("父段不超上限（含硬切容差）",
          all(len(b["parent"]) <= chunker.PARENT_MAX + 100 for b in blocks2))

    csv = "date,city,amount\n2026-05-01,深圳,100\n2026-05-02,广州,200"
    blocks3 = chunker.chunk_document(csv, "csv")
    check("csv 表头进父段", "表头" in blocks3[0]["parent"] and "date,city,amount"
          in blocks3[0]["parent"], blocks3[0]["parent"][:60])
    check("csv 每行子段都带表头", all(c.startswith("date,city,amount")
                                     for c in blocks3[0]["children"]),
          str(blocks3[0]["children"]))
    check("空文本返回空", chunker.chunk_document("", "txt") == [])


# ---------------------------------------------------------------- 2. 存储
def t_store():
    tmp = tempfile.mkdtemp(prefix="kb_test_")
    try:
        store = KBStore(os.path.join(tmp, "kb.sqlite"))
        doc_id = store.add_doc("测试文档", "/tmp/a.md", "md", 500, "hash_a", "bge-m3")
        store.add_chunks(doc_id, [(0, "父段0", "子段0", "标题", _vec([1.0, 0.0])),
                                  (1, "父段1", "子段1", "标题", None)])
        check("stats 计数正确", store.stats()["docs"] == 1
              and store.stats()["chunks"] == 2
              and store.stats()["embedded"] == 1, str(store.stats()))
        check("内容哈希幂等", store.has_hash("hash_a") == (doc_id, "测试文档")
              and store.has_hash("hash_x") is None)
        rows = store.all_chunks()
        check("all_chunks 带 doc 标题", rows[0][2] == "测试文档" and rows[0][7] is not None
              and rows[1][7] is None)
        store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 3. 检索
def _mk_store(tmp):
    store = KBStore(os.path.join(tmp, "kb.sqlite"))
    d1 = store.add_doc("报销制度", "a.md", "md", 100, "h1", "bge-m3")
    d2 = store.add_doc("考勤制度", "b.md", "md", 100, "h2", "bge-m3")
    # d1 命中"报销"：向量 [1,0]；d2 无向量（纯关键词可命中）
    store.add_chunks(d1, [(0, "报销流程：第一步提交发票。第二步主管审批。",
                           "报销流程 提交发票", "报销流程", _vec([1.0, 0.0]))])
    store.add_chunks(d2, [(0, "考勤制度：迟到三次算旷工。",
                           "考勤制度 迟到 旷工", "考勤制度", None)])
    return store


def t_retriever():
    tmp = tempfile.mkdtemp(prefix="kb_test_")
    try:
        store = _mk_store(tmp)
        # 向量通道：问题向量接近 [1,0] → 命中报销
        hits = retriever.search("报销流程怎么走", store, top_k=2,
                                embed_fn=lambda ts: [[1.0, 0.1] for _ in ts])
        check("向量命中报销文档", hits and hits[0]["title"] == "报销制度",
              str([(h["title"], h["score"]) for h in hits]))
        check("引用 ref 格式 kb:doc:chunk", hits and hits[0]["ref"].startswith("kb:"),
              hits[0]["ref"] if hits else "")
        check("via 标注向量通道", hits and hits[0]["via"] == "vector+keyword")
        # 关键词通道：不给 embed_fn 但库里有向量 → 仍会调注入的 embed_fn；
        # 注入恒零向量 → 向量分 0，纯关键词也能命中"考勤"
        hits2 = retriever.search("考勤 迟到", store, top_k=2,
                                 embed_fn=lambda ts: [[0.0, 0.0] for _ in ts])
        check("关键词兜底命中考勤文档",
              any(h["title"] == "考勤制度" for h in hits2),
              str([(h["title"], h["score"]) for h in hits2]))
        check("父段归并后父段原文完整", hits2 and all("parent" in h for h in hits2))
        store.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 4. 契约
def t_plugin_contract():
    tmp = tempfile.mkdtemp(prefix="kb_test_")
    try:
        root = os.path.join(tmp, "uploads")
        os.makedirs(root)
        os.environ["KB_ALLOWED_ROOTS"] = root
        os.environ["KB_DB_PATH"] = os.path.join(tmp, "kb.sqlite")
        with open(os.path.join(root, "报销制度.md"), "w", encoding="utf-8") as f:
            f.write("# 报销流程\n\n第一步提交发票。第二步主管审批。\n")
        fake_vecs = [[1.0, 0.0, 0.0]] * 64      # 切分块数未知，给足即可

        # 越界路径被拒（审计 P1 #16 同款边界）
        r = kbplugin.run({"mode": "ingest", "path": "C:/Windows/win.ini"}, {})
        check("越界路径 → PATH_NOT_ALLOWED",
              not r["ok"] and r["error"]["code"] == "PATH_NOT_ALLOWED",
              str(r.get("error", {}).get("code")))

        # Ollama 不可用 → 导入被拒（绝不静默导入无向量文档）
        r2 = kbplugin.run({"mode": "ingest", "path": os.path.join(root, "报销制度.md")}, {})
        # 本机若真装了 Ollama+bge-m3，这条会通过——两种结果都算契约正确
        if not r2["ok"]:
            check("Ollama 不可用 → KB_UNAVAILABLE",
                  r2["error"]["code"] == "KB_UNAVAILABLE", str(r2["error"]["code"]))
        else:
            check("Ollama 可用时导入成功", r2["ok"] and r2["data"]["chunks"] > 0,
                  str(r2["data"])[:120])

        # 注入 fake embedder 的完整 ingest（绕开真实 Ollama）
        # 两个坑（实测踩过）：
        #   a. 用第二个文件——本机真装了 Ollama 时上一发真实导入已入库，
        #      同内容会被哈希幂等跳过；
        #   b. 切第二个临时库——若 r2 用真实 bge-m3（1024 维）入了库，
        #      fake 的 3 维问题向量与它做余弦会维度不齐（INTERNAL）。
        with open(os.path.join(root, "考勤制度.md"), "w", encoding="utf-8") as f:
            f.write("# 考勤制度\n\n迟到三次算旷工。早退两次算旷工。\n")
        orig = kbplugin.embedder.embed
        kbplugin.embedder.embed = lambda ts: fake_vecs[:len(ts)]
        try:
            os.environ["KB_OLLAMA_BASE"] = "http://127.0.0.1:1"   # 逼 unavailable 分支
            kbplugin.embedder.available = lambda: True            # 但放行检查
            os.environ["KB_DB_PATH"] = os.path.join(tmp, "kb_fake.sqlite")  # 隔离维度
            r3 = kbplugin.run({"mode": "ingest",
                               "path": os.path.join(root, "考勤制度.md"),
                               "title": "考勤制度"}, {})
            check("fake embedder 导入成功且带分块数",
                  r3["ok"] and r3["data"]["chunks"] > 0, str(r3["data"])[:150])
            # 重复导入 → 幂等跳过
            r4 = kbplugin.run({"mode": "ingest",
                               "path": os.path.join(root, "考勤制度.md")}, {})
            check("重复导入内容哈希幂等跳过",
                  r4["ok"] and r4["data"]["skipped"] == 1, str(r4["data"])[:120])
            # search 带引用——锚在必然入库的考勤文档上（真实 Ollama 是否可用
            # 会影响"报销制度"是否入库，runner 与单跑环境不同，不能依赖它）
            r5 = kbplugin.run({"mode": "search", "question": "考勤 迟到 旷工",
                               "top_k": 2}, {})
            check("search 返回引用 refs", r5.get("ok") and r5["data"]["refs"]
                  and all(x.startswith("kb:") for x in r5["data"]["refs"]),
                  str(r5.get("error") or r5["data"].get("refs")))
            check("search 命中标题正确",
                  r5.get("ok") and r5["data"]["hits"][0]["title"] == "考勤制度",
                  str(r5["data"]["hits"][0]["title"] if r5.get("ok") and r5["data"]["hits"] else ""))
            # status
            r6 = kbplugin.run({"mode": "status"}, {})
            # r6 读的是 fake 阶段切出去的 kb_fake.sqlite，恒为 1 份文档
            check("status 统计正确", r6["ok"] and r6["data"]["docs"] == 1
                  and r6["data"]["chunks"] >= 1, str(r6["data"])[:120])
        finally:
            kbplugin.embedder.embed = orig
            os.environ.pop("KB_OLLAMA_BASE", None)
    finally:
        os.environ.pop("KB_ALLOWED_ROOTS", None)
        os.environ.pop("KB_DB_PATH", None)
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    t_chunker()
    t_store()
    t_retriever()
    t_plugin_contract()
    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print(("PASS " if ok else "FAIL ") + name + (("  | " + detail) if detail and not ok else ""))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
