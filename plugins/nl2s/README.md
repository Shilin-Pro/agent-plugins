# nl2s —— 自然语言 → SQL → 结果行

> 契约唯一标准：`agent-plugins/contract/plugin_protocol.md`
> 共享实现：`agent-plugins/pluginlib/`（envelope / validate / cli，本插件一行没改）

## 1. 职责边界

| 做 | 不做 |
|---|---|
| 读 catalog 选表 | 解析 Excel / CSV |
| 生成 SQL（云端 DeepSeek V4.1 Flash（deepseek-flash）） | 建表 / 灌数 |
| 安全校验（单条 SELECT + LIMIT） | 生成 catalog 元数据 |
| 只读执行 SELECT | 任何写操作 |

不 import e2s 的任何代码，两边只通过 `data/catalog/<db>/` 交换数据。

## 2. 目录

```
plugins/nl2s/
├── manifest.json        给主 LLM 看的唯一入口（≤300 token）
├── plugin.py            run(params, ctx)，用 pluginlib.guarded 包装
├── cli.py               python -m plugins.nl2s.cli describe|run
├── selector.py          阶段 a：BM25 选表（纯 Python，不调 LLM）
├── faq.py               阶段 b0：FAQ+RAG 口径知识检索（v1.2.0 新增）
├── faq_import.py        e2s schema prompt → FAQ 知识库草稿（导入工具）
├── prompt_builder.py    阶段 b：拼 prompt（只含选中表，硬上限 2000 字符）
├── guard.py             阶段 c：SQL 安全校验 + 自动补 LIMIT
├── columns.py           阶段 c 补充：执行前列名核对（把「哪张表有哪列」喂给纠错）
├── db.py                阶段 d：只读执行 + JSON 安全化 + _call_llm 封装
├── compat.py            接 pluginlib（不改 pluginlib）
└── tests/
    ├── selftest_selector.py   14 题选表/预算自测（不调 LLM）
    ├── selftest_guard.py      29 条 guard 用例（不调 LLM）
    ├── selftest_faq.py        32 条 FAQ+RAG 用例（fake embedder 全离线）
    ├── eval_e2e.py            12 题真实端到端（连 MySQL + 调云端）
    └── acceptance.py          契约 4 项验收
```

## 3. 流程与预算

```
用户问题
   │
   ├─ a) select_tables(question, index)         预算 < 200ms，实测 ~1ms，绝不调 LLM
   │      · 读 catalog/_index.json + _glossary.json（缺失自动降级纯 BM25）
   │      · 中文按 1-gram + 2-gram 切词，BM25Okapi(k1=1.5, b=0.75)
   │      · glossary 命中给对应表 +100 分（压制 BM25，修「客单价」这类业务词）
   │      · Top3 + 外键补全 + 连通性裁剪（断开的分支直接剪掉）
   │
   ├─ b0) faq.lookup(question, db)              FAQ+RAG 口径知识检索（v1.2.0）
   │      · 知识源 = e2s schema prompt 抽离的 FAQ（data/faq/<db>/*.md）
   │      · FAQ 精确层：变体/触发核心子串命中，<1ms，零网络
   │      · RAG 语义层：本地 bge-m3 余弦兜底模糊问法；Ollama 不可用降级纯关键词
   │      · 命中转 glossary_hits 格式注入 prompt；与 selector 术语按 term 去重
   │
   ├─ b) build_prompt(...)                      预算 < 2000 字符，实测平均 1735
   │      · 只放选中的 1~3 张表 .md，不放全 10 张
   │      · 子集枚举 + 保真→紧凑降级，优先保住 JOIN 链不断
   │      · 紧凑渲染保留「取值」列（否则模型把 alipay 写成「支付宝」）
   │
   ├─ c) guard_sql(sql)                         → (sql, 错误码 or None)
   │      · 只允许单条 SELECT / WITH；禁多语句
   │      · 禁 INTO OUTFILE / DUMPFILE / LOAD_FILE / LOAD DATA / SLEEP / BENCHMARK
   │      · 禁写操作与 DDL、禁系统库；字面量先置空，不误伤中文取值
   │      · 自动补 LIMIT（缺省 max_rows=100，超限收紧）
   │
   └─ d) execute(sql, db, max_rows)             → list[dict]，上限 100 行
          · SET SESSION TRANSACTION READ ONLY
          · Decimal→float，date/datetime→ISO 字符串（json.dumps 不炸）

执行失败 → 纠错回路（最多 1 次）：原 SQL + 真实错误 + 同一份表结构 → 重写
仍失败 → SQL_FAILED
```

### 为什么「切分」不是优化而是正确性修复

全库 schema 8843 字符，本地 qwen 在 num_ctx=4096 下只进去 2050 token（截断 65%），
模型看不见后半段就编造列名（实测编出 `c.city_name`）。

## 3.5 FAQ+RAG 口径知识层（v1.2.0）

**背景**：e2s 能力底座的 `build_schema_prompt` 产出过一份 8000+ 字符完整 prompt——
业务术语公式、口径映射、时间基准、一对多警告、枚举规则。这些防错知识此前没进
nl2s 主链路（主链路只读 catalog 单表 .md），实测暴露的口径错误（客单价分母、
GMV 冒充销售额、相对时间查 0 行）大多源于此。整份塞回已被实测否掉（截断 65%），
所以改成**按需取用**：把知识抽成 FAQ 条目，检索命中的才注入。

**复合框架**（`faq.py`）：

| 层 | 机制 | 成本 | 覆盖 |
|---|---|---|---|
| FAQ 精确层 | 问题命中条目「变体/触发核心」子串（`_core()` 剥疑问词） | <1ms，零网络 | 高频问法，确定性 |
| RAG 语义层 | 本地 bge-m3 余弦（条目向量缓存 `.vec_cache.json`，sha256 幂等） | ~30ms（缓存热） | 模糊问法兜底 |
| 关键词兜底 | 2-gram/英文词命中率 ≥0.15 | 0 | RAG 不可用时 |

三层可以叠加补足：FAQ 命中但名额未满时，RAG/关键词继续补剩余名额——
「销售额的时间怎么算」FAQ 命中销售额口径，时间基准靠语义补上，
口径 + 防错一起注入（否则模型用 `CURRENT_DATE()` 过滤返回 0 行）。

**关键设计**：

- 命中输出 glossary_hits 兼容格式 `{term, tables, formula}`，走
  `build_prompt` 现有注入通道，注入逻辑零改动；与 selector 的 `_glossary.json`
  按 term 双向子串去重（glossary 优先，FAQ 纯增量）。
- `formula` 截断 ≤160 字符，注入不挤占表结构预算（主表主键字段实测保住）。
- Ollama 失败 → 进程级冷却 300s（期间纯关键词），绝不阻塞主链路；
  `rag_error` 进 trace 可观测。
- token 兜底分只算 2-gram/英文整词——单字 1-gram 噪音大（「的」「时」会被算
  成交集），实测会注入不相关条目。
- 开关：`NL2S_FAQ=0` 全关（回滚）、`NL2S_FAQ_RAG=0` 只用 FAQ 层、
  `NL2S_FAQ_TOPK=2` 单次最多注入条数。指标快路径不受影响（faq 只在 LLM 链路）。

**知识库维护**：

```
data/faq/<db>/*.md          生效知识（### Q: 分节 + 变体/表/字段/答/禁用 行）
data/faq/<db>/.vec_cache.json   条目向量缓存（自动生成，可删）
data/faq/_drafts/           faq_import 生成的草稿（待人工校准）
```

新库导入后一句话生成草稿（e2s prompt → FAQ 化）：

```
python -m plugins.nl2s.faq_import --prompt ../excel2mysql/prompt_final.txt --db 新库名
```

补每条的 `变体:`（业务问法触发词）、校准 `答:` 里的字段名，移入 `data/faq/<db>/`
即被检索。**变体质量决定 FAQ 层命中率**，值得花 5 分钟挑业务真实问法。

**实测**（真实 Ollama bge-m3，2026-11-19）：

| 问法 | layer | 命中 | 耗时 |
|---|---|---|---|
| 最近3天的销售额 | faq | 销售额口径 + 时间基准（变体「最近3天」直击） | 3ms |
| 销售额的时间怎么算 | faq+rag | 销售额口径 + 金额字段语义 | 428ms |
| 各城市客单价 | faq+kw | 客单价 + 人均消费 | 45ms |
| 时间相关的知识 | rag | 时间基准（纯语义，FAQ 零命中） | 30ms |

测试：`python -m plugins.nl2s.tests.selftest_faq`（32 条，fake embedder 全离线，
已注册进 `run_all_tests.py` offline 组）。
因此 prompt 只放选中的 1~3 张表，平均 1735 字符，完整进 context。

## 4. 错误码

来自 contract 第 4 节，本插件实际会返回的：

| code | 触发场景 | hint |
|---|---|---|
| `BAD_PARAMS` | 缺 db / question，类型不对 | 改参数重试 |
| `NO_SCHEMA_FOUND` | BM25 最高分 < 0.8 且无术语命中；或模型判 NO_SQL | 换带业务名词的问法 |
| `SQL_UNSAFE` | 非单条 SELECT / 含危险关键字 / 多语句 | 插件内部重写一次 |
| `SQL_FAILED` | 执行报错，纠错 1 次后仍失败 | 换问法或核对 catalog |
| `DB_UNAVAILABLE` | 连不上 MySQL | 运维 |
| `TIMEOUT` | 总耗时超 ctx.timeout_s | 缩小问题范围 |
| `INTERNAL` | LLM 调用失败 / 兜底 | 记日志 |

## 5. 用法

```bash
# cwd = E:\dify实战\agent-plugins
set PYTHONIOENCODING=utf-8

python -m plugins.nl2s.cli describe
python -m plugins.nl2s.cli run --params '{"db":"excel_import","question":"每个城市的订单数"}'
python -m plugins.nl2s.cli run --params-file p.json
echo '{...}' | python -m plugins.nl2s.cli run --stdin
```

作为库用：

```python
from plugins.nl2s.plugin import run
env = run({"db": "excel_import", "question": "平均客单价是多少"},
          {"catalog_dir": r"E:\dify实战\agent-plugins\data\catalog",
           "timeout_s": 120, "dry_run": False})
# env = {"ok": True, "data": {"rows": [...], "sql": "...", "table_used": [...],
#                             "columns": [...], "row_count": 1, "repairs": 0},
#        "meta": {"elapsed_ms": 3120, "plugin": "nl2s", "version": "1.0.0", ...}}
```

四个阶段也可单独测：

```python
from plugins.nl2s.selector import load_index, select_tables
from plugins.nl2s.prompt_builder import build_prompt
from plugins.nl2s.guard import guard_sql

idx = load_index(CATALOG, "excel_import")
tables = select_tables("每个城市的订单数", idx)
sql, err = guard_sql("SELECT 1 FROM 04_fact_order", 100)
```

## 6. 实测数字

见 `tests/eval_result.json`（每题的选中表 / prompt 字符 / 选表耗时 / 生成耗时 / SQL / 行数）。

- 选表：14 题 Top1 = 14/14，Top3 = 14/14；最慢 ~6ms（预算 200ms）
- prompt：12 题平均 1735 字符，最大 1920，超 2000 的 0 题
- 端到端：12 题 11 题执行成功（唯一失败是 LLM 网络超时，非逻辑缺陷）
- guard：29 条用例全过（含 15 条恶意/危险输入）
- 纠错回路：实测只跑 1 次；两次都坏时返回 SQL_FAILED

## 7. 依赖

- Python：`E:\dify实战\excel2mysql\.venv\Scripts\python.exe`（pandas/sqlalchemy/pymysql 已装）
- MySQL 与 LLM 配置复用 `E:\dify实战\excel2mysql\.env`，**密码与 key 不进代码、不进日志、不进返回结果**
- 生成 SQL 走云端 DeepSeek V4.1 Flash（deepseek-flash）（`core._call_llm`），不用本地 Ollama

## 空结果修复 + 可疑全表总数质询（v1.1.0，2026-11-19）

LLM 路径的两道保险（borrowed：Dify 实验台 V3 实体探测回路 × WrenAI 值画像，收窄版；`empty_repair.py`）：

1. **空结果修复**：SQL 合法但 0 行 → 先做**确定性值画像匹配**（catalog「取值」列 + `SELECT DISTINCT` 实查，0 LLM），字面量唯一命中就直接改写（如 `LIKE '%iphone%'` → `'Apple iPhone 15 128G 蓝色'`）；匹配不出才给 LLM 重写**一次**，重新过 guard。字面量与取值完全一致 → 判定"真没数据"，一次 LLM 都不花。
2. **可疑全表总数质询**：SQL 里**没有任何实体过滤条件**、而问题剥掉指标词后还有实体词（`suspicious_total`）→ 疑似模型"取值列找不到就丢条件"返回全局总数 → LLM 质询三选一：补条件 / NO_SQL / 确认全局统计。配套把生成规则 4 从「取值列没有就不写该条件」改为「映射到取值列全称，或 NO_SQL，**绝不省略条件**」。
3. **指标快路径实体词守卫**（`metrics.try_answer`）：问题剥掉指标/维度/量词后剩下的实体词必须被维度取值覆盖（如"小米"∈品牌取值），否则 skip 回退 LLM——否则「iPhone 卖了多少件」会命中"卖了多少件"指标返回全库总数（实测 21 = 全库件数）。
4. **选表文档增强**（`selector.load_index`）：BM25 文档纳入表 `.md` 正文（含取值样本），实体问法不再 `NO_SCHEMA_FOUND`；品牌别名（苹果/华为/…）走 `_glossary.json`。

红线：PII 列（姓名/手机号等）不探测、不重写、不进 LLM prompt（`is_pii_column`，与 orchestrator/pii.py 同规则子集）；每次查询最多 3 次 DISTINCT + 0~1 次 LLM；绝不做开放 ReAct 循环（ARCHITECTURE-REVIEW 3.4）。

测试：`plugins.nl2s.tests.selftest_empty_repair`（43 条，offline，注入 probe_fn/llm_fn 全离线）。
