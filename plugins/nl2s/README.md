# nl2s —— 自然语言 → SQL → 结果行

> 契约唯一标准：`agent-plugins/contract/plugin_protocol.md`
> 共享实现：`agent-plugins/pluginlib/`（envelope / validate / cli，本插件一行没改）

## 1. 职责边界

| 做 | 不做 |
|---|---|
| 读 catalog 选表 | 解析 Excel / CSV |
| 生成 SQL（云端 DeepSeek-V3） | 建表 / 灌数 |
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
├── prompt_builder.py    阶段 b：拼 prompt（只含选中表，硬上限 2000 字符）
├── guard.py             阶段 c：SQL 安全校验 + 自动补 LIMIT
├── columns.py           阶段 c 补充：执行前列名核对（把「哪张表有哪列」喂给纠错）
├── db.py                阶段 d：只读执行 + JSON 安全化 + _call_llm 封装
├── compat.py            接 pluginlib（不改 pluginlib）
└── tests/
    ├── selftest_selector.py   14 题选表/预算自测（不调 LLM）
    ├── selftest_guard.py      29 条 guard 用例（不调 LLM）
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
- 生成 SQL 走云端 DeepSeek-V3（`core._call_llm`），不用本地 Ollama
