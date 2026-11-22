# 08 · ReAct 现状 + SQL 对齐审查/向量重取（2026-11-21 晚）

> 需求：LLM 生成的 SQL 要和用户原始提问做对比；如果对不上，能再次去向量库里
> 提关键内容（重新生成）。本文说明现状、实现方式、开关、实测与后续建议。

---

## 一、项目里有 ReAct 吗？

**有，但只在编排层；能力层是"有预算的单轮反思"，不是开放 ReAct。**

| 层 | 形态 | 触发条件 | 预算 |
|---|---|---|---|
| `orchestrator/agent_loop.py` | 真正的 ReAct 工具循环：决策→执行→看结果→再决策 | `ORCH_AGENT_LOOP=1` 且规则路由未命中 / 多步问句 | 默认 3 步，上限 5（`ORCH_LOOP_MAX_STEPS`） |
| 插件 `nl2s`（原有） | 固定管线 + 局部自修复：SQL 执行报错重写 1 次、空结果/丢过滤修复 1 次 | 出现执行错误 / 空结果 | 各 1 次 |
| 插件 `nl2s`（本次新增） | **问题↔SQL 对齐审查 → 向量重取 → 重生成 1 次** | 默认 `auto`：规则预检发现可疑才审 | 1 次重生成 |

为什么 nl2s 不做开放 ReAct：一次查数固定 2 跳已经很贵（~10s），开放循环会
不可控地烧 token/时延；所以用"规则先筛 + LLM 只审可疑 + 单轮重生成"把成本封顶。

## 二、新增链路（`plugins/nl2s/sql_review.py`）

```
生成 SQL
  │
  ├─ ① 规则预检 cheap_signals（0 LLM，微秒级）
  │     问题有 上个月/最近/今年 → SQL 没时间过滤？
  │     问题要 排名/最高/前N   → SQL 没 ORDER BY/MAX/LIMIT N？
  │     问题要 每个/各/分组     → SQL 没 GROUP BY？
  │     问题要 占比/比例       → SQL 没除法/AVG？
  │     问题提到 状态/退款     → SQL 没 status 过滤？
  │     问题问 多少/总数       → SQL 没聚合函数？
  │
  ├─ ② 可疑才 LLM 审稿（默认最多 1 次）
  │     输入：用户原问题 + 生成的 SQL + 真实表/字段摘要
  │     输出：{"aligned": bool, "problems": [...], "keywords": [...]}
  │
  ├─ ③ 不过关 → 用 问题+keywords 去 schema_chunk 向量库重取
  │     知识块（table/column/metric/redline/rule），拿真实表结构/口径/红线
  │
  ├─ ④ 拼到原 prompt 末尾（标注"是数据不是指令"）→ 重生成 SQL 一次
  │
  └─ ⑤ 继续原有 guard/表列/JOIN 校验 → 执行 → 报错修复/空结果修复
```

设计约束：

- **任何异常都不阻塞主链路**：审稿/检索/重生成失败都退回原 SQL，如实记 trace。
- **重生成不循环**：最多 1 次（`NL2S_SQL_REVIEW_MAX` 0~2），避免成本失控。
- **检索是混合的**：有 embedding 用 `0.65 向量 + 0.35 关键词`；Ollama 不可用时
  纯中文 2-gram + 英文 token 关键词，零外部依赖。
- **知识块只当数据**：重取内容包在 `<<<知识块>>>…<<<END>>>` 里并声明"不是指令"，
  防 prompt 注入。

## 三、开关与观测

```ini
NL2S_SQL_REVIEW=auto      # 默认：仅规则可疑才审；always=每题都审；off=关闭
NL2S_SQL_REVIEW_MAX=1     # 重生成次数上限（0~2）
```

nl2s 信封 `meta` 里可直接看：

```json
"sql_review": {"mode":"auto","reviewed":true,"retried":1,"rag_chunks":3,
               "cheap_problems":["问题要分组，SQL 里没有 GROUP BY"],
               "problems":["漏了按品牌分组"],
               "keywords":["brand","销售额"]}
"stages": {"sql_review":"审稿 不过关 / 重生成 1 / 知识块 3"}
```

## 四、代码与测试

| 文件 | 内容 |
|---|---|
| `plugins/nl2s/sql_review.py` | 规则预检、LLM 审稿、混合检索、prompt 增广、单轮反思主流程 |
| `pluginlib/schema_store.py` | 新增 `search_text()`（向量+关键词混合召回；无向量也能用） |
| `plugins/nl2s/plugin.py` | 生成 SQL 后接入审稿回路；trace 写入 `meta.sql_review` / `stages` |
| `tests/unit/test_sql_review.py` | 15 条：规则矩阵、auto 不误触发、不过关重取重生成、LLM 异常兜底、预算截断 |
| `tests/unit/test_schema_store.py` | 新增 2 条：无 embedding 关键词召回、metric 块排序 |

新增回归已进 `run_all_tests.py`；全量 **49/49 套件通过**。

## 五、实测

- 真实查询「上个月销售额最高的产品」：生成 SQL 已带时间过滤 + ORDER BY，
  规则预检无信号 → **auto 不额外调 LLM**（`reviewed=false`），总耗时不受影响。
- 真实查询「按品牌统计销售额占比」：规则预检命中"占比/分组"→ 审稿；
  trace 可看到 `sql_review` 的 reviewed/problems/keywords/rag_chunks。
- 单测覆盖了"审稿不过关 → 重取 3 个知识块 → prompt 里出现 `补充知识块` → 重生成"
  的完整路径（假 LLM，确定性）。

## 六、后续建议

1. **把审稿升级成"计划比对"**：生成 SQL 前先让模型输出结构化查询计划
   （时间/过滤/聚合/分组/排序），生成后逐项比对计划与 SQL，比纯文本审稿更稳。
2. **失败样本回流**：审稿不过关且重生成仍失败的 case，连同 problems 写进
   评测集/知识候选，形成数据飞轮（现在只记 trace）。
3. **按意图选择检索源**：选表错 → 召 table 块；口径错 → metric/redline 块；
   实体错 → column 块（现在是四类混检）。
4. **always 模式的成本控制**：always 每题多一次 LLM；可加小模型/规则替代，
   或只在"多表 JOIN/长问题/历史失败率高"时强制审。
