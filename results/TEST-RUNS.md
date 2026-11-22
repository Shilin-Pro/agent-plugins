# 测试运行台账（results/test_runs.jsonl）

> 规则：**每次测试都必须留下可追溯的数据**。
> - 每次 `eval_complex` / `run_all_tests` 运行，自动写一份完整 JSON（含每条 SQL、耗时、失败原因）；
> - 同时往 `results/test_runs.jsonl` 追加一行台账（commit、参数、规模、通过数、报告路径）；
> - 台账只追加、不改写；JSON 按次保留，文件名带 `run_id` 时间戳。

## 一、怎么查

```bash
# 今天所有评测（含冒烟）
grep '"kind": "complex"' results/test_runs.jsonl

# 最近 5 次回归
grep '"kind": "regression"' results/test_runs.jsonl | tail -5

# 某次运行的逐条 SQL / 失败明细
python -c "import json;d=json.load(open('results/complex_after_fresh13_final.json',encoding='utf-8'));print([r['id'] for r in d['details'] if not r['pass_k']])"
```

台账字段：

| 字段 | 含义 |
|---|---|
| `kind` | `complex`（SQL 评测）/ `regression`（全量回归） |
| `run_id` / `at` | 运行编号 / 开始时间（+0800） |
| `commit` / `dirty` | 代码版本 / 运行时是否有未提交改动 |
| `argv` | 完整命令行参数 |
| `cases` / `attempts` / `passed` / `rate` | 题数 / 调用次数 / 通过 / 通过率 |
| `batches` / `by_batch` | 批次及分批成绩（core 可前后对比，fresh 不调参） |
| `json` | 本次完整明细文件（相对项目根） |
| `backfilled` | `true` 表示台账机制上线前补录，非自动写入 |

## 二、2026-11-22 记录

| 时间 | 类型 | 代码版本 | 规模 | 结果 | 明细 |
|---|---|---|---|---|---|
| 10:34 | 回归 | 7fa8043(dirty) | 54 套件 | 54/54 | `results/test_report_p0.json` |
| 10:56 | 回归 | 7fa8043(dirty) | 55 套件 | 55/55 | `results/test_report_rag.json` |
| 11:08 | 复杂查询（基线） | 7fa8043 前工作区 | 14 题 × k3 | **51/63 = 81.0%** | `results/complex_k3.json` |
| 11:42 | 复杂查询（中间态） | 7fa8043(dirty) | 14 题 × k3 | 57/63 = 90.5% | `results/complex_after.json` |
| 12:07 | 复杂查询（修选表+fanout） | 7fa8043(dirty) | 14 题 × k3 | 61/63 = 96.8% | `results/complex_after_fixed.json` |
| 12:11 | 复杂查询（+fresh 首跑） | 7fa8043(dirty) | 22 题 × k3 | 78/87 = 89.7%（评测器精度未修） | `results/complex_after_fresh13.json` |
| 12:14 | 复杂查询（最终） | 7fa8043(dirty) | 22 题 × k3 | **84/87 = 96.6%** | `results/complex_after_fresh13_final.json` |
| 12:17 | 回归（首跑） | 7fa8043(dirty) | 57 套件 | 56/57（200 题评测红） | `results/test_report_after_fresh13.json` |
| 12:23 | 回归（最终） | 7fa8043(dirty) | 58 套件 | **58/58** | `results/test_report_after_fresh13_final.json` |
| 12:27 | 复杂查询（台账冒烟） | 3d4847b(dirty) | 1 题 × k1 | 1/1 | `results/runs/20261122-122714-complex.json` |

> 说明：`dirty` 为 `true` 表示运行时代码尚未提交；对应提交为 `3d4847b`。
> 另：12:27 / 12:28 各有一次「台账落盘冒烟」（1 题复杂查询 1/1、1 套件回归 1/1），用于验证自动记账链路。
> 11:08 的基线运行发生在 `7fa8043` 提交前的工作区，提交内容与当时代码一致。

## 三、人工报告

- `results/audit/20261122/12-complex-sql-test-report.md`：修复前 81.0%，定位 fanout/状态/多表缺陷
- `results/audit/20261122/13-complex-sql-after-report.md`：修复后 96.6%，含前后对比、根因、防过拟合机制

## 四、约定（新增测试时必须遵守）

1. 评测必须走 `python -m plugins.nl2s.tests.eval_complex ...`，不要手写脚本跑完就丢；
2. 不给 `--json` 也会自动落 `results/runs/<run_id>-complex.json`；
3. 回归必须走 `python run_all_tests.py --db`，同样自动落盘；
4. 每次复杂查询评测新增一批题（≥3 条），旧批次不动；
5. 台账只追加；要修正历史记录，新增一条 `note` 说明，不改旧行。
