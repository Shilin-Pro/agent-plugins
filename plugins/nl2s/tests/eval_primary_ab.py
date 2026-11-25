# -*- coding: utf-8 -*-
"""主表仲裁 A/B 评测：同一批真实问法，量"仲裁层"对选表指标的影响。

A/B 两组怎么跑
--------------
  A（基线）  select_tables_detail 原样——现在的线上行为；
  门控统计  每题过 needs_arbitration，记录触发率与触发原因；
  B（实验）  触发的题调仲裁（真 LLM 或 --mock 决定性 mock），
            primary_override 应用后重选，其余题沿用 A 的结果。

配置与 eval_selection_recall 完全一致（k=6, max_tables=6, RAG 补表开），
所以 A 组数字应当与那个评测逐题相同——对不上就说明本脚本有 bug。

--mock 是什么：不用联网的决定性"实体→表"映射（订单→*_fact_order、
退款→*refund…）。它模拟的是"仲裁管道把主体改对"的下限，
**不是 LLM 的真实准确率**；真 LLM 模式（默认）才是上线效果。

跑法
----
  python -m plugins.nl2s.tests.eval_primary_ab                # 真 LLM
  python -m plugins.nl2s.tests.eval_primary_ab --mock         # 离线决定性
  python -m plugins.nl2s.tests.eval_primary_ab --json out.json
退出码：0 正常（库/样本缺失时跳过）。
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
sys.path.insert(0, ROOT)

from plugins.nl2s import selector as S                     # noqa: E402
from plugins.nl2s import primary_arbiter as PA             # noqa: E402
from plugins.nl2s.tests import eval_selection_recall as ER  # noqa: E402

# mock 仲裁的实体→表映射（按具体度排序：先业务对象后泛词）
_MOCK_HINTS = (
    (("退款", "退货", "退单", "退钱"), "refund"),
    (("支付", "付款", "实付", "收款"), "payment"),
    (("发货", "物流", "快递", "送达", "签收"), "shipment"),
    (("评价", "评分", "评论", "晒单"), "review"),
    (("状态变更", "操作人", "状态日志"), "status_log"),
    (("订单", "下单", "购买", "成交"), "fact_order"),
    (("库存", "售价", "上架", "商品", "产品"), "dim_product"),
    (("客户", "会员", "用户"), "dim_customer"),
    (("分类", "品类", "品牌"), "dim_category"),
)


def mock_decide(question, cand):
    """决定性 mock 仲裁：返回候选表名或 None（=ABSTAIN）。"""
    q = str(question or "").lower()
    for words, key in _MOCK_HINTS:
        if any(w in q for w in words):
            for n in cand:
                if key in str(n).lower():
                    return str(n)
    return None


def local_llm_factory(model, base):
    """本地 Ollama 通道（云端 402 时的替代）：包住 dbmod.call_llm 的签名。

    think:false 必须带——qwen3.5 默认把推理塞进 thinking 通道，content 空串
    （2026-11-24 实测，见 eval_k_sweep_e2e.local_generate_sql 同款注释）。
    结果不可与云端直接对比，报告须标注。
    """
    import urllib.request

    def _call(messages, timeout=None, **kw):
        payload = {"model": model, "stream": False, "think": False,
                   "messages": list(messages or []),
                   "options": {"temperature": 0, "num_predict": 160}}
        req = urllib.request.Request(
            base.rstrip("/") + "/api/chat", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=int(timeout or 120)) as r:
            out = json.loads(r.read().decode())
        return (out.get("message") or {}).get("content") or ""
    return _call


def run_ab(cases, db, catalog_dir, use_mock=False, k=6, max_tables=6):
    index = S.load_index(catalog_dir, db)
    if not index:
        return None
    glossary = S.load_glossary(catalog_dir, db)
    relations = S.load_relations(catalog_dir, db)
    names = {str(t.get("name")) for t in index["tables"]}
    try:
        from pluginlib.schema_store import SchemaStore
        store = SchemaStore()
    except Exception:  # noqa: BLE001
        store = None

    tmp_cache = tempfile.mkdtemp(prefix="ab_cache_")
    rows = []
    try:
        for q, gt in cases:
            sup = [t for t in ER._supplement(db, q, store) if t in names]
            d_a = S.select_tables_detail(q, index, glossary=glossary,
                                         relations=relations, k=k,
                                         max_tables=max_tables, supplement=sup)
            picked_a = list(d_a.get("tables") or [])
            fired, gate = PA.needs_arbitration(d_a, q)
            row = {"q": q, "gt": sorted(gt), "a_tables": picked_a,
                   "a_primary": d_a.get("primary"),
                   "a_top1": bool(picked_a) and picked_a[0] in gt,
                   "a_top3": bool(set(picked_a[:3]) & gt),
                   "a_cover": gt <= set(picked_a),
                   "fired": fired, "gate": gate,
                   "primary": None, "b_tables": picked_a, "b_primary":
                   d_a.get("primary"), "ms": 0, "cached": False,
                   "llm": False, "error": None}
            if fired:
                # 仲裁候选池与线上同源：pre_cut 优先（2026-11-24），mock 校验
                # 也按这个池——mock 从残池挑永远救不回被裁掉的答案表。
                cand = PA._candidate_pool(d_a)
                if use_mock:
                    row["primary"] = mock_decide(q, cand)
                    row["llm"] = row["primary"] is not None
                else:
                    fp_t = time.time()
                    info = PA.arbitrate(q, db, catalog_dir, index, d_a,
                                        cache_dir=tmp_cache)
                    row["ms"] = int((time.time() - fp_t) * 1000)
                    row["primary"] = info.get("primary")
                    row["cached"] = bool(info.get("cached"))
                    row["llm"] = row["primary"] is not None
                    row["error"] = info.get("error")
                if row["primary"]:
                    d_b = S.select_tables_detail(q, index, glossary=glossary,
                                                 relations=relations, k=k,
                                                 max_tables=max_tables,
                                                 supplement=sup,
                                                 primary_override=row["primary"])
                    row["b_tables"] = list(d_b.get("tables") or [])
                    row["b_primary"] = d_b.get("primary")
                    row["b_source"] = d_b.get("primary_source")
            row["b_top1"] = bool(row["b_tables"]) and row["b_tables"][0] in gt
            row["b_top3"] = bool(set(row["b_tables"][:3]) & gt)
            row["b_cover"] = gt <= set(row["b_tables"])
            rows.append(row)
    finally:
        if store is not None:
            store.close()
        shutil.rmtree(tmp_cache, ignore_errors=True)
    return rows


def _pct(x, n):
    return (100.0 * x / n) if n else 0.0


def summarize(rows):
    n = len(rows)
    out = {"n": n}
    for side in ("a", "b"):
        out[side] = {
            "top1": sum(r[side + "_top1"] for r in rows),
            "top3": sum(r[side + "_top3"] for r in rows),
            "cover": sum(r[side + "_cover"] for r in rows),
        }
    fired = [r for r in rows if r["fired"]]
    out["fired_n"] = len(fired)
    out["gates"] = {}
    for r in fired:
        out["gates"][r["gate"]] = out["gates"].get(r["gate"], 0) + 1
    out["arb_ok"] = sum(1 for r in fired if r["primary"])
    out["arb_ms_total"] = sum(r["ms"] for r in fired)
    out["overturned"] = [
        {"q": r["q"], "gate": r["gate"], "a": r["a_primary"],
         "b": r["b_primary"], "gt": r["gt"],
         "a_top1": r["a_top1"], "b_top1": r["b_top1"],
         "a_tables": r["a_tables"], "b_tables": r["b_tables"]}
        for r in rows if r["fired"] and r["primary"]
        and r["b_primary"] != r["a_primary"]]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="主表仲裁 A/B 评测")
    ap.add_argument("--db", default="excel_import")
    ap.add_argument("--catalog-dir", default="")
    ap.add_argument("--mock", action="store_true",
                    help="不联网：用决定性实体映射代替真 LLM")
    ap.add_argument("--local", action="store_true",
                    help="走本地 Ollama qwen3.5:4b（云端 402 时的替代通道）；"
                         "结果不可与云端模型直接对比，报告里须标注")
    ap.add_argument("--local-model", default="qwen3.5:4b-4k")
    ap.add_argument("--local-base", default="http://127.0.0.1:11434")
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)

    if args.local:
        import plugins.nl2s.db as _dbmod
        _dbmod.call_llm = local_llm_factory(args.local_model, args.local_base)
        PA.dbmod.call_llm = _dbmod.call_llm
        print("[本地模型] %s @ %s（方向性证据，非云端结论）"
              % (args.local_model, args.local_base))

    pdb = ER.platform_db()
    if not pdb:
        print("[跳过] 找不到平台缓存库（data/platform/platform.db）")
        return 0
    cases = ER.load_cases(pdb)
    if not cases:
        print("[跳过] query_pattern 里没有可用样本")
        return 0
    catalog_dir = args.catalog_dir or os.path.join(ROOT, "data", "catalog")

    rows = run_ab(cases, args.db, catalog_dir, use_mock=args.mock)
    if rows is None:
        print("[跳过] catalog 里没有库 %s 的表索引" % args.db)
        return 0
    s = summarize(rows)
    n = s["n"]

    mode = "mock（决定性实体映射）" if args.mock else "真 LLM"
    print("样本 %d 条   仲裁：%s" % (n, mode))
    print("-" * 62)
    print("              %-14s %-14s" % ("A 基线", "B 仲裁"))
    print("Top1 准确率   %-14s %-14s" % (
        "%.1f%% (%d)" % (_pct(s["a"]["top1"], n), s["a"]["top1"]),
        "%.1f%% (%d)" % (_pct(s["b"]["top1"], n), s["b"]["top1"])))
    print("Top3 命中率   %-14s %-14s" % (
        "%.1f%% (%d)" % (_pct(s["a"]["top3"], n), s["a"]["top3"]),
        "%.1f%% (%d)" % (_pct(s["b"]["top3"], n), s["b"]["top3"])))
    print("全覆盖        %-14s %-14s" % (
        "%.1f%% (%d)" % (_pct(s["a"]["cover"], n), s["a"]["cover"]),
        "%.1f%% (%d)" % (_pct(s["b"]["cover"], n), s["b"]["cover"])))
    print("-" * 62)
    print("门控触发 %d/%d（%.1f%%）  原因分布 %s"
          % (s["fired_n"], n, _pct(s["fired_n"], n),
             json.dumps(s["gates"], ensure_ascii=False)))
    print("仲裁判出 %d 条   仲裁总耗时 %dms   主表被改变 %d 条"
          % (s["arb_ok"], s["arb_ms_total"], len(s["overturned"])))
    if s["overturned"]:
        print("")
        print("主表变化明细：")
        for o in s["overturned"]:
            mark = "✓" if (o["b_top1"] and not o["a_top1"]) else (
                "✗" if (o["a_top1"] and not o["b_top1"]) else "→")
            print("  [%s] %s" % (mark, o["q"][:40]))
            print("       门控=%s  A主表=%s → B主表=%s" % (
                o["gate"], o["a"], o["b"]))

    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)) or ".",
                    exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"mode": "mock" if args.mock else "llm",
                       "summary": s, "rows": rows}, f,
                      ensure_ascii=False, indent=1)
        print("\n报告：%s" % args.json)
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    sys.exit(main())
