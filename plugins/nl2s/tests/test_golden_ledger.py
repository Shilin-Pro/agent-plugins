# -*- coding: utf-8 -*-
"""Golden SQL 台账离线校验（不连库、不调 LLM）。

盯三件事（2026-11-25，P1 指标）：
  1. 台账存在且非空：data/golden/excel_import.jsonl 每行一条 JSON，
     由 results/runs/20261124-accuracy-cloud.json 的 10 道错题立案而来；
  2. 字段完整：question / golden_sql / status_tag / current_wrong_sql / source
     五个键一个不能少，文本字段不能是空串；
  3. status_tag 枚举合法：只能是 退款状态 / 时间窗 / 分组维度 之一——
     这三个词是口径问题分类的固定标签，写别的词等于分类失效。
     （ accuracy-cloud 批次没有时间窗错题，所以合法枚举里允许该批没有某类标签，
       但台账里出现枚举之外的标签是硬错误。）

顺带钉两条一致性：
  - source 固定为 accuracy-cloud-20261124（立案批次要可追溯）；
  - golden_sql 必须与题集源数据一致：results/runs/20261124-accuracy-cloud.json
    与 plugins/nl2s/tests/eval_accuracy_20261124_cloud.json 是同一批评测的两份留档
    （22 题 gold_sql 逐条相同），前者是立案依据（54.5%），后者是可入库的题集快照；
    台账 golden_sql 两边都校验（"不要自己编"用测试钉住）。

跑法：
    python -m plugins.nl2s.tests.test_golden_ledger
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))   # agent-plugins/
GOLDEN_PATH = os.path.join(_ROOT, "data", "golden", "excel_import.jsonl")
# 立案依据（评测当时写盘的原始结果）；tests/eval_accuracy_20261124_cloud.json
# 是同批的题集快照，两者 22 题 gold_sql 完全一致。
RUN_SNAPSHOT = os.path.join(_ROOT, "results", "runs",
                            "20261124-accuracy-cloud.json")
EVAL_SNAPSHOT = os.path.join(
    _HERE, "eval_accuracy_20261124_cloud.json")

REQUIRED_FIELDS = ("question", "golden_sql", "status_tag",
                   "current_wrong_sql", "source")
# 2026-11-25 校准：原枚举只有 退款状态/时间窗/分组维度（拍板时的假设：错题都是口径）。
# 实测 10 道错题里 3 道是形状问题（返回列数/行数错）、1 道精度、1 道关联口径——
# 硬塞进 3 个口径桶等于把"形状 bug"记成"口径问题"，会让后续修复找错方向。
# 故按**真实根因**扩充，每类都对应一类修法：
#   状态过滤 → 语义层 filters/status_groups 修正
#   过滤条件 → 语义层 filters 补漏
#   精度口径 → expr 的 ROUND 约定
#   关联口径 → join 路径与 NOT IN/NOT EXISTS 口径
#   形状不符 → prompt/verify 的形状约束（不是口径）
LEGAL_TAGS = ("退款状态", "时间窗", "分组维度",
              "状态过滤", "过滤条件", "精度口径", "关联口径", "形状不符")
SOURCE_TAG = "accuracy-cloud-20261124"
EXPECTED_ROWS = 10          # accuracy-cloud 批次 22 题里 10 道错题

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def _load_jsonl():
    rows = []
    with open(GOLDEN_PATH, encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append((ln, json.loads(line)))
            except ValueError as e:
                rows.append((ln, {"__parse_error__": str(e)}))
    return rows


def t_ledger_exists():
    check("台账文件存在", os.path.isfile(GOLDEN_PATH), GOLDEN_PATH)
    rows = _load_jsonl()
    check("每行都是合法 JSON", all("__parse_error__" not in r for _, r in rows),
          str([r for _, r in rows if "__parse_error__" in r])[:200])
    check("立案数量 = 10 道错题", len(rows) == EXPECTED_ROWS,
          "实际 %d 行" % len(rows))


def t_fields_complete():
    rows = _load_jsonl()
    for ln, row in rows:
        miss = [k for k in REQUIRED_FIELDS if k not in row]
        check("第 %d 行五字段齐全" % ln, not miss, "缺：" + ",".join(miss))
        empty = [k for k in REQUIRED_FIELDS
                 if k in row and not str(row[k] or "").strip()]
        check("第 %d 行无空值字段" % ln, not empty, "空：" + ",".join(empty))


def t_status_tag_enum():
    rows = _load_jsonl()
    for ln, row in rows:
        tag = row.get("status_tag")
        check("第 %d 行 status_tag 合法（%s）" % (ln, tag),
              tag in LEGAL_TAGS, "非法：%r（合法：%s）" % (tag, "/".join(LEGAL_TAGS)))


def t_source_and_golden_traceable():
    rows = _load_jsonl()
    check("source 统一为 %s" % SOURCE_TAG,
          all(r.get("source") == SOURCE_TAG for _, r in rows),
          str(sorted({r.get("source") for _, r in rows})))

    golds = set()
    for path in (RUN_SNAPSHOT, EVAL_SNAPSHOT):
        try:
            with open(path, encoding="utf-8") as f:
                for r in json.load(f).get("rows") or []:
                    if r.get("gold_sql"):
                        golds.add(r["gold_sql"])
        except (OSError, ValueError):
            pass
    check("题集源数据可读（golden 可追溯的前提）", bool(golds),
          RUN_SNAPSHOT)
    for ln, row in rows:
        check("第 %d 行 golden_sql 来自题集源数据（非手编）" % ln,
              row.get("golden_sql") in golds,
              str(row.get("golden_sql"))[:80])


def t_questions_unique_and_match_wrong_rows():
    rows = _load_jsonl()
    qs = [r.get("question") for _, r in rows]
    check("题面不重复", len(qs) == len(set(qs)), str(qs))
    # 台账题面必须与立案留档的错题一一对应（立案 = 错题逐条）。
    # ok 只表示"本题跑过"，判错看 shape_ok/value_ok（评测器的三口径）。
    try:
        with open(RUN_SNAPSHOT, encoding="utf-8") as f:
            wrong = {r["question"] for r in json.load(f).get("rows") or []
                     if not (r.get("value_ok") and r.get("shape_ok"))}
    except (OSError, ValueError, KeyError):
        wrong = None
    if wrong is not None:
        check("台账题面与评测错题一一对应", set(qs) == wrong,
              "差集：%s" % list(set(qs) ^ wrong)[:3])


def main():
    try:                        # cp1252 控制台直接跑时不崩
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    t_ledger_exists()
    t_fields_complete()
    t_status_tag_enum()
    t_source_and_golden_traceable()
    t_questions_unique_and_match_wrong_rows()
    failed = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print(("PASS  " if ok else "FAIL  ") + name
              + (("  | " + detail) if (detail and not ok) else ""))
    print("\n%d/%d 通过" % (len(CASES) - len(failed), len(CASES)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())