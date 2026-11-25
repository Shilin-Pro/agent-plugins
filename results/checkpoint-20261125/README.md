# 检查点归档 · 2026-11-25

冻结本次行动的全部可核对资产。**这不是摘要，是原始文件副本**。

## 本检查点对应的代码状态

```
737eded chore(test): 补入漏提交的3个文件——T0/T1测量脚本、token测量脚本、Golden台账测试（均已注册进套件）
a86fd37 feat: 阶段2-4落地——循环写闸门下沉(P0，四例测试)+口径Registry单一源+Golden台账校正+T0/T1真实基线+token四类估算+README/INDEX纠偏（offline 74/74，offline+db 88/88）
70073ea feat: 11/24-25大批——滑动窗口重写+verify/reflect/replan+repick+e2s增量upsert+交易动词召回+前端重构；补入7个此前悬空核心文件；截断契约对齐（offline 69/69，offline+db 83/83）；摘除误提交的kc测试sqlite；gitignore补运行时/探针/残留规则
b16a498 feat(nl2s): 红线按表取 + 缓存按表失效 + 口径一致性体检
```

## 资产清单

| 文件 | 是什么 | 怎么用 |
|---|---|---|
| `行动台账-20261125.md` | 阶段 0–4 的计划 + 实际执行台账 | 查"当初为什么这么改" |
| `regression-20261125-125131-regression.json` | 最终全量回归报告（90/90） | 复现 `run_all_tests.py --db` |
| `healthcheck-offline-69.json` | 行动开始时的离线体检（69/69） | 对照"改之前" |
| `healthcheck-db-83.json` | 行动开始时的连库体检（82/83，含唯一一红） | 对照"改之前" |
| `t0t1-baseline-20261125.json` | T0/T1 真实基线（真连 MySQL + 218 轮历史回算） | 后续优化的对照组 |
| `token-calibration-20261125.json` | token 四类估算（决策/生成/总结/窗口） | 预算校准的起点 |
| `golden-ledger-excel_import.jsonl` | 10 道错题 Golden 台账（含根因标签） | 口径修复的验收清单 |
| `registry-fingerprint.txt` | 口径 Registry 联合指纹快照 | 判断口径有没有被动过 |

## Registry 指纹

```
excel_import = c75f00d87f533b3c
```

指纹 = SHA256(semantics + 术语表 + 红线 + FAQ 的规范化 JSON)[:16]。
任何一份口径内容变化，指纹就变，qcache 的数据版本随之变化（缓存自动失效）。

## 验收口径（本检查点成立的条件）

- offline 套件 **90/90** 全绿（含 5 个新增：循环写闸门四例、口径 Registry、Golden 台账、T0/T1 schema、token 四类）
- offline+db 套件 **90/90** 全绿
- 写闸门四例：允许/拒绝/decision 缺失/guard 异常全部通过
- 发布门禁四项：语义版本/权限范围/行级过滤/数据水位全部有断言

## 明确未完成（不伪造）

1. **LLM 路径复测**：8 条口径修复已进 FAQ，但"生成模型是否因此改对"需要云端额度跑
   `eval_nl2s_accuracy` 全量 22 题。当前仍记为 54.5%（12/22），没有更新为更高的数字。
2. **token measured 列**：四类估算的实测列仍为 null（待跑云端真实请求）。
3. **数据水位缺口**：e2s 增量 upsert 仍无 `_batch_id`/`_synced_at`，做不了镜像删除；
   `test_release_gate.py` 用"断言没有"的方式把缺口钉住，补上时会红。
4. **FastAPI 唯一入口的测试迁移**：文档已落档，`tests/team` 直连 8800 的用例未迁。
