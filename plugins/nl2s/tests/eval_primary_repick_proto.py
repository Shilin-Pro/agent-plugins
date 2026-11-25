"""原型验证：主表驱动重调（primary-driven re-pick）能否提升候选集质量。

设计：主表由规则/仲裁定下后，用关系图的"跳数衰减"重排候选，而不是只挪主表位置。
  1) 从 primary 在 JOIN 图（无向）上 BFS，得到每张表到主表的跳数 hop
  2) 乘性衰减：final = bm25_norm × decay(hop)
     decay: 0跳=1.0, 1跳=1.0, 2跳=0.7, 3跳=0.4, 断链=0.15
     —— 乘性，不是加性；低分词不会因为 +bonus 冲到前面（避 +70 旧坑）
  3) 按 final 重排候选，断链表排最后但仍保留（关系图可能不全，不硬删）
  4) 兜底：重排后若 top-k 无任何表过 min_score，退回原排序

指标（候选集质量，不是主表位置）：
  - GT 命中：gt ⊆ picked
  - 噪声数：|picked - gt|（越少越好）
  - 平均跳数：picked 中各表到 primary 的平均 hop（越少越好）
  - 断链数：picked 中不可达表数量

用法：python -m plugins.nl2s.tests.eval_primary_repick_proto
"""
import json
import os
import sys
from collections import deque

sys.path.insert(0, os.getcwd())

from plugins.nl2s import selector as S

_DECAY = {0: 1.0, 1: 1.0, 2: 0.7, 3: 0.4}


def build_adj(relations):
    adj = {}
    for child, parents in (relations or {}).items():
        for parent, _col in parents:
            adj.setdefault(child, set()).add(parent)
            adj.setdefault(parent, set()).add(child)
    return adj


def hop_map(primary, relations):
    adj = build_adj(relations)
    hops = {primary: 0}
    q = deque([primary])
    while q:
        cur = q.popleft()
        for nb in adj.get(cur, ()):
            if nb not in hops:
                hops[nb] = hops[cur] + 1
                q.append(nb)
    return hops


def repick(detail, index, relations, primary, max_tables=6, min_score=0.8):
    """按主表跳数衰减重排 detail['tables']，返回 (新表序, hop映射)。"""
    scores = detail.get("scores") or {}
    hops = hop_map(primary, relations)
    # BM25 归一化到 [0,1]（尺度不一：md 长的表分虚高）
    mx = max([abs(v) for v in scores.values()] or [1.0]) or 1.0
    def final(n):
        h = hops.get(n, 99)
        dec = _DECAY.get(h, 0.15)
        return (abs(scores.get(n, 0.0)) / mx) * dec
    cand = list(detail.get("tables") or [])
    ranked = sorted(cand, key=lambda n: (-final(n), -scores.get(n, 0.0), n))
    # 兜底：重排后 top 无任何表过阈值 → 退回原排序（防关系图错误全军覆没）
    top = ranked[:max_tables]
    if top and not any(scores.get(n, 0.0) >= min_score for n in top):
        return list(cand), hops
    return top, hops


def quality(picked, gt, primary, hops):
    p = set(picked)
    g = set(gt or [])
    hs = [hops.get(n, 99) for n in picked]
    return {
        "hit": g <= p,
        "noise": len(p - g),
        "avg_hop": sum(hs) / len(hs) if hs else 0.0,
        "broken": sum(1 for h in hs if h >= 99),
    }


def main():
    cat = "data/catalog"
    db = "excel_import"
    idx = S.load_index(cat, db)
    glo = S.load_glossary(cat, db)
    rel = S.load_relations(cat, db)
    ab = json.load(open("results/runs/20261124-ab-llm.json", encoding="utf-8"))
    cases = [(r["q"], set(r["gt"]), r.get("a_primary"), r.get("b_primary"))
             for r in ab["rows"]]
    # e2e 的 6 道触发题用 B 主表（仲裁结果），其余用基线主表
    e2e_q = {r["q"] for r in json.load(open("results/runs/20261124-ab-e2e.json", encoding="utf-8"))["rows"]}

    stat = {"a": [], "b": [], "repick": []}
    print("%-38s | %-22s | %-22s | %-22s" % ("题目", "A基线 命中/噪声/跳", "B仲裁 命中/噪声/跳", "重调后 命中/噪声/跳"))
    print("-" * 118)
    for q, gt, a_primary, b_primary in cases:
        da = S.select_tables_detail(q, idx, glossary=glo, relations=rel,
                                    k=6, max_tables=6)
        primary = b_primary if (q in e2e_q and b_primary) else (da.get("primary") or a_primary)
        # B = 带 override 的重选（当前行为：只挪主表）
        db_detail = S.select_tables_detail(q, idx, glossary=glo, relations=rel,
                                           k=6, max_tables=6,
                                           primary_override=b_primary if q in e2e_q else None)
        rp, hops = repick(db_detail, idx, rel, primary, max_tables=6)

        qa = quality(da["tables"], gt, primary, hop_map(primary, rel))
        qb = quality(db_detail["tables"], gt, primary, hops)
        qr = quality(rp, gt, primary, hops)
        for k, v in (("a", qa), ("b", qb), ("repick", qr)):
            stat[k].append(v)
        if q in e2e_q or qa != qr:
            fmt = lambda x: "%d/%d/%.1f" % (1 if x["hit"] else 0, x["noise"], x["avg_hop"])
            print("%-38s | %-22s | %-22s | %-22s" % (q[:38], fmt(qa), fmt(qb), fmt(qr)))

    print("\n=== 汇总（85 题）===")
    for k, name in (("a", "A 基线"), ("b", "B 现仲裁"), ("repick", "重调原型")):
        rows = stat[k]
        print("%-10s 命中 %d/85  平均噪声 %.2f  平均跳数 %.2f  含断链题 %d" % (
            name, sum(r["hit"] for r in rows),
            sum(r["noise"] for r in rows) / len(rows),
            sum(r["avg_hop"] for r in rows) / len(rows),
            sum(1 for r in rows if r["broken"] > 0)))


if __name__ == "__main__":
    main()
