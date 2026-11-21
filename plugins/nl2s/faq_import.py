# -*- coding: utf-8 -*-
"""faq_import：把 e2s 生成的 schema prompt 切成 FAQ 知识库草稿。

背景：nl2s 的 FAQ+RAG 检索（faq.py）消费 data/faq/<db>/*.md。知识源头是
e2s 能力底座的 build_schema_prompt 产物（如 excel2mysql/prompt_final.txt）——
里面有业务术语公式、口径映射、数据事实（时间基准/一对多/枚举规则），
这些正是 SQL 生成最缺的「口径知识」。

本工具做「结构化切分 + 草稿生成」，不做全自动改写：
  1. 按 Markdown 标题切块；
  2. 跳过纯表结构节（## 表：xxx——那部分 catalog 单表 .md 已覆盖，不重复入库）；
  3. 每块生成一条 FAQ 草稿（Q=标题清理，答=块正文，变体=TODO 人工补）；
  4. 写到 data/faq/_drafts/<db>_faq_draft.md，人工校准后移入 data/faq/<db>/ 生效。

用法：
  python -m plugins.nl2s.faq_import --prompt ../excel2mysql/prompt_final.txt --db excel_import

为什么不全自动：变体（触发词）决定 FAQ 精确层的命中率，需要按业务问法人工挑选；
规则能保证「不漏节、不丢内容」，把人工工作量压缩到只补变体。
"""
import argparse
import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
_AGENT_ROOT = os.path.dirname(os.path.dirname(_HERE))          # agent-plugins/
DEFAULT_DRAFT_DIR = os.path.join(_AGENT_ROOT, "data", "faq", "_drafts")

_HEAD_RX = re.compile(r"^(#{1,4})\s+(.*)$")
_TABLE_SECTION_RX = re.compile(r"^表[:：]")                     # ## 表：xxx → 纯表结构
_SKIP_WORDS = ("输出格式", "权威来源声明")                       # 通用声明节，不进 FAQ


def _clean_title(t):
    """去掉 emoji / 括号注释 / 标点，得到干净的 Q 干。"""
    t = re.sub(r"[\U0001F300-\U0001FAFF#\*`]", "", t)          # emoji 与标记
    t = re.sub(r"[（(].*?[)）]", "", t)                         # 括号注释
    return t.strip(" ：:，,。")


def split_prompt(text):
    """schema prompt → [(标题, 正文, 级别)]，跳过纯表结构与通用声明节。"""
    sections, cur_title, cur_level, cur_lines = [], "", 0, []
    for line in (text or "").replace("\r\n", "\n").splitlines():
        m = _HEAD_RX.match(line)
        if m:
            if cur_title and any(l.strip() for l in cur_lines):
                sections.append((cur_title, "\n".join(cur_lines).strip(), cur_level))
            cur_title, cur_level = m.group(2).strip(), len(m.group(1))
            cur_lines = []
        else:
            cur_lines.append(line)
    if cur_title and any(l.strip() for l in cur_lines):
        sections.append((cur_title, "\n".join(cur_lines).strip(), cur_level))

    out = []
    for title, body, level in sections:
        if _TABLE_SECTION_RX.match(title):
            continue                                            # 表结构节：catalog 已有
        if any(w in title for w in _SKIP_WORDS):
            continue
        out.append((title, body, level))
    return out


def render_draft(db, sections):
    """切块 → FAQ 草稿文本。变体留 TODO，人工补齐后才生效。"""
    lines = [
        "# FAQ 草稿 · %s" % db,
        "",
        "> 由 faq_import 从 e2s 生成的 schema prompt 自动切分（%d 块）。" % len(sections),
        "> 人工校准：补 `变体:`（业务问法触发词）、修 `答:` 的字段名为本库真实列名，",
        "> 然后移到 data/faq/%s/*.md 生效（faq.py 加载 + FAQ/RAG 检索）。" % db,
        "",
    ]
    for i, (title, body, level) in enumerate(sections, 1):
        q = _clean_title(title) or ("知识条目 %d" % i)
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
        if len(body) > 600:                                     # 长节保留头部，防草稿失控
            body = body[:600].rstrip() + "\n…（草稿截断，入库前精简）"
        lines.append("### Q: %s？" % q if not q.endswith("？") else "### Q: %s" % q)
        lines.append("变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）")
        lines.append("表: TODO-涉及表名（逗号分隔）")
        lines.append("答: %s" % body.replace("\n", " ")[:400])
        lines.append("")
    return "\n".join(lines)


def main(argv=None):
    import sys
    try:                        # cp1252 控制台直接跑时不崩（与 server.py 同款修复）
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser(description="e2s schema prompt → FAQ 知识库草稿")
    ap.add_argument("--prompt", required=True, help="schema prompt 文件路径（e2s 产物）")
    ap.add_argument("--db", required=True, help="目标库名（决定 data/faq/<db>）")
    ap.add_argument("--out", default=None, help="草稿输出路径（默认 data/faq/_drafts/<db>_faq_draft.md）")
    args = ap.parse_args(argv)

    try:
        with open(args.prompt, encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise SystemExit("读不到 prompt 文件 %s：%s" % (args.prompt, e))

    sections = split_prompt(text)
    if not sections:
        raise SystemExit("没有切出可用知识节（全是表结构或空节），无需生成 FAQ。")

    draft = render_draft(args.db, sections)
    out = args.out or os.path.join(DEFAULT_DRAFT_DIR, "%s_faq_draft.md" % args.db)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(draft)

    print("已切分 %d 个知识节 → %s" % (len(sections), out))
    for title, _, _ in sections:
        print("  - %s" % title)
    print("下一步：补每条的 `变体:` 与 `表:`，校准后移入 data/faq/%s/ 即被 nl2s 检索。" % args.db)


if __name__ == "__main__":
    main()
