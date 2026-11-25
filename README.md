# agent-plugins —— e2s / nl2s / dml 独立插件 + 主 LLM 调度器

> 一句话：四个能力插件（e2s/nl2s/dml/kb）各自能独立跑，主 LLM 只读它们的 manifest 做调度。
>
> `e2s` 不暴露给主 LLM（manifest 里 `"expose_to_llm": false`）：它的 `path`
> 必须是 `data/uploads` 下的真实文件，对话里给不出来，留在 tools 里只占预算。
> 导入走网页「导入 Excel」，页面按名字直连 dispatch，不经过模型。
> 读走 nl2s（自由 SQL，只读），写走 dml（固化模板，参数绑定）。

## 架构

```
   用户指令 ---> +-------------------+
                 |  platform_fastapi |  唯一对外 HTTP 入口（uvicorn，
                 |  (FastAPI)        |  装配 platform_app 的 Store/Gate/Cache）
                 +---------+---------+
                           |
                 +---------v---------+
                 |  platform_app     |  业务实现：对话/看板/导入/审计
                 |  (server=内部库)   |  自学习（纠错→候选→审批）；不再直接对外
                 +---------+---------+
                           |
                 +---------v---------+
                 |  orchestrator     |  主 LLM：看 manifest 决策
                 |  (harness)        |  子进程调插件，拿回信封
                 +---------+---------+
                           |
              +------------+------------+
              v                         v
      +---------------+   +---------------+   +---------------+
      |  e2s 插件     |   |  nl2s 插件    |   |  dml 插件     |
      |  Excel -> 表  |   |  问题 -> SQL  |   |  固化写操作    |
      +-------+-------+   +-------+-------+   +-------+-------+
              |                   ^                   |
              |  写 catalog       |  读 catalog       |  只看模板
              +-------------------+                   |
                                    tasks.json <------+
```

**核心约束**：能力层（插件）只依赖 `manifest.json` + 信封协议，不依赖 orchestrator。
换 harness 不用改插件。

**知识流向**：e2s 导入时生成 catalog + 规则（生成→程序核对→另一 LLM 复核）
→ 切块入向量库（`data/kb/kb.sqlite` 的 `schema_chunk` 表，与 kb 文档同库不同表）
→ nl2s 按需召回。用户纠错走自学习 agent：联合学习 → 澄清（≤2 轮）→ 知识候选
→ boss/ops 审批 → 写入向量库，并同步替换/暂停相关缓存 pattern。
`e2s` 不暴露给主 LLM（`"expose_to_llm": false`）：它的 path 必须是 data/uploads
下的真实文件，对话里给不出来；导入由网页直连 dispatch。

## 反思在哪（2026-11-25 校准：两层 → 四层）

项目里现在的"反思/检查"共**四层**，各管一段，最后由反射控制器仲裁：

| 层 | 形态 | 触发 | 预算 |
|---|---|---|---|
| 编排层 `orchestrator/agent_loop.py` | 真 ReAct 工具循环：决策→执行→看结果→再决策 | `ORCH_AGENT_LOOP=1` 且规则路由未命中/多步问题 | 默认 3 步（上限 5），由 `ORCH_LOOP_MAX_STEPS` 控制 |
| `sql_review`（`plugins/nl2s/sql_review.py`） | 静态审稿：规则预检（0 成本）→ 可疑才 LLM 审稿 → 向量重取 → 重生成 1 次 | 默认 `auto`：只有规则发现可疑才审 | 最多 1 次重生成 |
| `verify` + `reflect`（`plugins/nl2s/verify.py` / `reflect.py`） | 结果定性（0 LLM）：0 行三分类/截断/维度/形状；冲突时按"实证 > 事实 > 启发式"仲裁出 accept / regenerate / ask_user / give_up | 每次执行后 | 0 LLM |
| `replan`（`plugins/nl2s/plugin.py`） | 带仲裁结论重新生成 SQL，再执行、**再 verify 一次** | 仅当 reflect 判 regenerate | 1 次 |

nl2s 的审稿解决的是"SQL 能跑、结果非空，但没回答用户问题"的静默错误：

```
用户问题
  → 选表(BM25) → FAQ/RAG 口径 → 拼 prompt → 生成 SQL
  → ① 规则预检（0 成本）：
       问题有上个月/最近…但 SQL 没时间过滤？
       问题要排名/前N/分组/占比/数量但 SQL 没对应结构？
       问题提到状态但 SQL 没 status？
  → ② 可疑才 LLM 审稿：只判"这条 SQL 是否回答了问题"，
       返回 problems（漏了什么）+ keywords（检索词）
  → ③ 不过关 → 用 question+keywords 去 schema_chunk 向量库
       （表结构/口径/红线/规则）重取知识块 → 拼回 prompt
  → ④ 重生成 SQL 一次（不循环），仍不过关就如实记录 trace 后继续执行
  → guard/表列/JOIN 校验 → 执行 → 报错修复/空结果修复（原有能力）
```

开关（不配就是推荐值）：

```ini
NL2S_SQL_REVIEW=auto     # auto（默认，仅可疑才审）/ always（每题都审）/ off
NL2S_SQL_REVIEW_MAX=1    # 最多重生成次数（0~2）
```

观测：nl2s 信封 `meta.sql_review` 会带 `reviewed/retried/rag_chunks/problems/keywords`，
`meta.stages.sql_review` 有一句摘要；`always` 模式下每条问题多一次 LLM 调用（约 +1~2s）。


## 目录

```
agent-plugins/
├── contract/plugin_protocol.md   插件契约（唯一标准）
├── pluginlib/                    契约实现 + schema_store（知识块向量存储）
├── plugins/
│   ├── e2s/                      Excel/CSV → MySQL + catalog + 知识块/规则
│   ├── nl2s/                     中文问题 → SQL → 结果行（只读）
│   └── dml/                      固化写操作模板（不允许自由 SQL）
├── orchestrator/                 主 LLM 调度器（expose_to_llm 裁剪工具清单）
├── platform_app/                 网页：对话/看板/导入 Excel/审计/自学习
│   └── learning.py               自学习 agent（联合学习/澄清/候选）
├── data/catalog/<db>/            插件间的数据交换格式（含 _prompt.md/_rules.json）
├── data/kb/kb.sqlite             kb 文档 + schema_chunk 知识块（同库不同表）
└── docs/                         模块职责 / 扩展指南
```

## 快速开始

```powershell
$env:PYTHONIOENCODING="utf-8"
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
cd E:\dify实战\agent-plugins

# 1. 看插件发现 + tools 预算（不调 LLM）
& $PY -m orchestrator.main --check

# 2. 端到端
& $PY -m orchestrator.main --query "excel_import 库里每个城市的订单数"

# 3. 插件单独跑（不经过 orchestrator）
& $PY -m plugins.nl2s.cli describe
'{"db":"excel_import","question":"每个城市的订单数"}' | & $PY -m plugins.nl2s.cli run --stdin

# 4. 平台网页（含「导入 Excel」：上传 → 预检 → 确认导入）
#    对外 HTTP 入口只有 FastAPI 一个（platform_fastapi.app.main:create_app，uvicorn 启动）；
#    需要装了 fastapi/uvicorn 的解释器（本机为 D:\Anaconda\python.exe，项目 venv 未装）：
cd platform_fastapi
& "D:\Anaconda\python.exe" run.py          # http://127.0.0.1:8800（路由文档 /api/docs）
# 注：python -m platform_app.server 是内部库的 http.server 实现（11600 行，已冻结）：
#     只提供 Store/Gate/Cache 等组件复用，它的 8800 端口**仅测试用**，不是对外入口
```

> **导入 Excel**（boss）：「导入 Excel」页可一次拖多个文件（批次目录 → e2s 原生目录批量，
> 表名参数作前缀）。流程：上传（只落盘）→ 预检（只读不写库，同名表会红字预警
> "DROP 重建"，提交需二次确认）→ 确认导入。结果里可见建表 DDL、
> "已注册到 SQL 生成知识库 N 张表"、生成的规则条数与知识块数。
> 查询走只读账号：新库需先 `GRANT SELECT ON \`新库\`.* TO '只读账号'@'%'`，页面直接给这句。
>
> **已有库没走过导入？** 看板「知识库（向量块）」面板可对任一库点「重建」：
> 只读实时结构 + 沿用现有中文说明（不重调 LLM），切块入向量库，不动数据。

## 自学习：纠错 → 知识

1. 数据回答卡片点「✎ 纠正这条」，用一句话说明哪里不对
   （按钮只出现在**最近一条带 SQL 的回答**上；点旧卡片不会再纠错错对象）
2. 学习 agent 联合学习（上一问 + SQL + 结果 + 纠正句）：
   - 信息够 → 产出规则候选 + **自动改写 SQL 并重跑**（回复里直接给新结果预览），
     同时**暂停同表族的相关缓存**（近似问法不再返回旧答案）
   - 信息不够 → 反问你（澄清最多 2 轮，输入「取消」退出）
   - 等待期间可以点「停止」放弃等待（后台可能仍会处理完，刷新会话可见结果）
3. boss 在数据看板、ops 在「写操作审计」页的「知识审批」面板通过/驳回
   （涉及口径的候选有 ⚠ 标记）；通过后规则写入向量库，修正 SQL 回填缓存 pattern
   （清 stale，恢复命中）。审批写向量库失败时知识卡会**保留在待审批**，可直接重试。

> 体验约定（2026-11-21 晚）：纠错后系统只会问**一个**必要问题，并给可点选项
> （含「取消」）；连续两轮问同一件事会直接转人工并明说"不会自动进知识库"；
> 转人工后输入「取消」可退出、补一句新口径可重开同一张卡，不会越点越多。



## 配置（换机器只看这一节）

代码里**没有绝对路径**，全部按 `__file__` 推导；需要改的用环境变量覆盖。
`.env.example` 可复制成 `.env`（已被 gitignore）。

| 变量 | 作用 | 默认 |
|---|---|---|
| `EXCEL2MYSQL_DIR` | excel2mysql 核心目录 | `agent-plugins` 的同级目录 |
| `CATALOG_DIR` | catalog 根目录 | `agent-plugins/data/catalog` |
| `AGENT_ROOT` | 插件包根（只在测试里用） | 按 `__file__` 推导 |
| `NL2S_DB_USER` / `NL2S_DB_PASSWORD` | 查数用的**只读**账号 | 回退到 `MYSQL_*`（仅本地演示） |
| `LLM_API_KEY` / `LLM_API_BASE` / `LLM_MODEL` | 真实 LLM 配置（**在 `excel2mysql/.env`，不在本目录**） | DeepSeek 官方 `https://api.deepseek.com` / `deepseek-flash`（V4.1 Flash）；可用同名环境变量临时覆盖 |
| `LLM_ENABLE_THINKING` | 思考模式（默认关：官方发 `thinking.type=disabled`，网关发 `enable_thinking=false`） | `0` |
| `LLM_DETERMINISTIC` / `LLM_TEMPERATURE` / `LLM_SEED` | 确定性：开启后文本模型一律 `temperature=0`；网关另加 `seed`（官方无 seed 参数） | `1` / `0.7`（确定性时实际发 0）/ `42` |
| `PLATFORM_DEFAULT_PASSWORD` | 平台账号口令（env/.env；缺省首次随机生成并落盘） | 无公开默认值 |
| `PLATFORM_DEMO_LOGIN` | 本机演示快捷登录（点角色直接进，仅 loopback） | `1`（对外部署设 `0`） |
| `PLATFORM_PORT` | 平台端口（唯一对外 HTTP 入口 = FastAPI；`platform_app/server.py` 仅内部组件复用/测试用） | `8800` |
| `PLATFORM_ROLE_DBS` | 角色可查库：`boss=*;analyst=excel_import,demo;cs=none` 或 JSON；不配=不限 | 空（不限） |
| `PLATFORM_MAX_UPLOAD_MB` / `PLATFORM_IMPORT_TIMEOUT` | 导入单文件上限 / e2s 导入超时 | `20` / `600` |
| `PLATFORM_MAX_BATCH_FILES` / `PLATFORM_MAX_BATCH_MB` | 批量导入一次的文件数 / 总量上限 | `20` / `200` |
| `ORCH_INPROC_WORKERS` / `ORCH_INPROC_ZOMBIE_MAX` | 进程内并发上限 / 超时卡死线程的残留上限 | `8` / `8` |
| `E2S_LLM_RULES` | 导入时是否让 LLM 生成规则（离线回归设 `0`） | `1` |
| `SCHEMA_DB_PATH` | 知识块存储覆盖（测试用；默认与 kb 同库） | `data/kb/kb.sqlite` |
| `KB_OLLAMA_BASE` / `KB_EMBED_MODEL` | 向量化端点 / 模型（kb 与知识块共用） | `127.0.0.1:11434` / `bge-m3` |

> 2026-11-21 已把真实 LLM 从 SiliconFlow 切到 **DeepSeek 官方 API**：
> `LLM_API_BASE=https://api.deepseek.com`、`LLM_MODEL=deepseek-flash`。
> 请求体按官方文档拼：思考开关是 `thinking.type`，不发 `enable_thinking` / `top_k` / `seed`。
> 配置源优先级：系统环境变量 > `excel2mysql/.env` > `环境变量.txt` > 代码默认值
> （注意 `环境变量.txt` 里如果单独一行写了 key，会覆盖 `.env` 里的 key）。

**查数必须走只读账号。** 建账号的最小授权：

```sql
CREATE USER 'bi_ro'@'127.0.0.1' IDENTIFIED BY '<强口令>';
GRANT SELECT ON excel_import.* TO 'bi_ro'@'127.0.0.1';
```

`nl2s` 会用这个账号连库，`dml`（写模板）和 `e2s`（建表灌数）仍用 `MYSQL_*` 的账号。
只读是数据库层保证的，不是靠 SQL 关键字黑名单。

## 实测结果

### 端到端（真实 LLM + 真实 MySQL）

| 指令 | 决策 | 跳数 | 总耗时 |
|---|---|---|---|
| 每个城市的订单数 | → nl2s | 2 | 15.7s |
| 销售额最高的前5个商品 | → nl2s | 2 | 17.3s |
| 订单 SO202601050001 什么状态 | → nl2s | 2 | 14.7s |
| 看看 case1.xlsx 的结构 | → e2s（参数错→自动重试成功）| 2 | 8.9s |
| 你好，你能做什么 | 不调插件 | 1 | 5.4s |

### 各层指标

| 指标 | 实测 | 预算 |
|---|---|---|
| tools token（模型可见 3 插件；e2s 已按 expose_to_llm 隐藏）| 313 | 300+60×(n-2)=360 |
| 决策 prompt | 461~637 字符 | — |
| 选表耗时 | 平均 0.5ms，最慢 5.6ms | 200ms |
| 选表 Top3 命中 | **14/14 = 100%** | — |
| SQL 生成 prompt | 平均 1735 字符 | 2000 |
| guard 用例 | 29/29 | — |
| 稳定性（3 题 × 3 次）| **9/9** | — |

> 上表 `tools token = 313` 是 **estimate()（字符分档）的估算**，不是实测：
> 2026-11-24 云端用「带 tools / 不带 tools 两次请求的 usage.prompt_tokens 相减」实测为
> **471**，估算低估 34%（数据 `results/runs/20261124-token-measurement.json`）。
> 预算公式 300+60×(n-2) 是按估算定的，改系数会让 3/4 插件超预算，属契约层决策，尚未拍板。
> 2026-11-25 按请求类型分了四类重估（决策+tools / 生成 SQL / 总结 / 会话窗口），
> 见 `orchestrator/tests/measure_tokens.py` 与 `results/runs/token-calibration-20261125.json`。

### prompt 瘦身效果（相对原始 schema prompt）

| 环节 | 字符数 | 相对原始 |
|---|---|---|
| 原始 schema prompt | 8843 | 100% |
| 清洗后 | 6538 | 74% |
| 切分后（平均）| **1753** | **20%** |

## 为什么要有 catalog 和切分

实测：本地 qwen3.5:4b 在 `num_ctx=4096` 时，8843 字符的 schema **只进去 2050 token**（截断 65%）。
模型看不到后半段字段，于是编造列名（实测输出了不存在的 `c.city_name`，真实列名是 `city`）。

所以切分不只是省 token，是**修复正确性**：1753 字符能完整进 context。

## 指标语义层（口径不在 prompt 里）

高频问题的口径不该交给模型去理解。`data/semantics/<db>.json` 把「指标」定义成
**唯一公式 + 固定过滤 + 允许的维度 + 取值字典**，程序拼 SQL，模型完全不参与。

```jsonc
{
  "key": "paid_sales",
  "name": "销售额（实付）",
  "synonyms": ["销售额", "成交额", "营业额", "销售金额"],
  "expr": "ROUND(COALESCE(SUM(o.paid_amount), 0), 2)",
  "base": "04_fact_order o",
  "filters": ["o.is_deleted = 0", "o.order_status IN {status:paid}"],
  "dims": ["city", "province", "channel", "month", "brand", "category"]
}
```

`status_groups` 是口径的唯一来源：`paid = completed + shipped + refunded` 只写一次。
GMV 和实付销售额是**两个指标**，不允许写「或」——实测两者差 1170 元，混在一起
就是那次「6 月销售额 19114 vs 15284」的根因。

**支持**：8 个指标 / 8 个维度、维度序列（每个城市）、取值过滤（深圳、Apple）、
时间（6月/上月/今年/去年/最近 N 天，**基准是数据截止日不是今天**）、前 N（LIMIT）。

**不支持就明确拒绝**，不是猜一个数糊弄：

| 问题 | 处理 |
|---|---|
| 上季度销售额 | 拒绝（季度语义未实现），不能当全时段总额 |
| 平均销售额 | 拒绝（SUM 不能冒充 AVG） |
| 销售额最高的城市 | 拒绝（极值语义未实现） |
| 各品牌的退款金额 | 拒绝（退款指标没有品牌维度） |
| 深圳的退款金额 | 拒绝（退款指标没有城市维度） |

拒绝后自动回退到原来的 LLM 全链路，用户不会看到报错。

### 跨库歧义：列出来让用户选

同一个词在不同库里可能是不同指标。例如「工单量」：

- 售后库命中「工单量」(3 字) → `ticket_count`
- 订单库命中「单量」(2 字) → `order_count`

**不替用户猜，也不交给 LLM 用默认库答**。系统会返回候选：

```
这句话有 2 种理解，请回复序号：

1. 工单量（库 demo_aftersale，命中「工单量」）
2. 订单数（库 excel_import，命中「单量」）
```

用户回 `1` 或 `2` 后按所选执行（同一会话内有效，10 分钟过期）。
只有多个库都能接住时才触发，正常问题不会多这一步。

> 注：同一库内两个指标并列（如「订单量和客户数」）不弹选择，因为那是「一次问两个」，
> 不是歧义，交给 LLM 一起答更合适。

**命中指标时**：`nl2s` 返回 `data.path = "metric"`、`gen_ms = 0`；
平台层还有一层前置路由，连「该不该调 nl2s」的那次 LLM 决策都省掉。

| 路径 | 耗时 | LLM 跳数 |
|---|---|---|
| 改之前（LLM 选表 + 生成 SQL） | ~15.7s | 2 |
| 指标路径（首次，含 import） | ~1.0s | **0** |
| 指标路径（热，HTTP 端到端） | **~61ms** | **0** |

热路径能到 61ms，靠两件事：平台常驻进程里 `nl2s` 走**进程内调用**（不再起子进程），
以及 `nl2s/db.py` 缓存了进程级 engine（连接池真正复用）。实测分发层：
子进程 1139ms → 进程内热 2ms。

改指标：编辑 `data/semantics/<db>.json` → 跑
`python -m plugins.nl2s.tests.selftest_metrics`（46 条，含黄金值对账）。

## 评测（200 题）

```
python -m plugins.nl2s.tests.eval_metrics_200 --json results/metrics_eval_200.json
```

20 个场景 × 5 种问法（正例）+ 20 个反例 × 5 种问法（必须拒绝）= 200 题。
黄金值用**独立写的 SQL** 在运行时算出，再和被测链路比对。

| 指标 | 结果 |
|---|---|
| 覆盖率（命中指标路径） | 100 / 100 |
| 准确率（命中后数值正确） | 100 / 100 |
| 正确拒绝率（该回退的都回退了） | 100 / 100 |
| 匹配延迟 P50 / P95 | 0.3ms / 0.4ms |

> ⚠️ 这 200 题是**自己写的回归集**，不是客户验收集。它的作用是锁住当前行为、
> 防止改同义词或口径时悄悄退化；不能拿这个 100% 对外承诺准确率。
> 真实准确率要用客户自己的问法重测（见下面的 pass^k）。

## 评测（真实问法集 · pass^k，对外的那个口径）

```
python -m plugins.nl2s.tests.eval_golden --k 3 --json results/golden_k3.json
python -m plugins.nl2s.tests.eval_golden --k 3 --strict --min-rate 0.95   # CI 门禁
```

- 用例在 `data/eval/<db>/golden_cases.jsonl`，一行一题，带**独立写的黄金 SQL**；
- **pass^k**：同一题跑 k 次（默认 3），k 次全对才算通过。单次对、k 次不对的
  题会被标成 `flaky`——这正是 pass^1 会高估的地方；
- 报告同时给 pass^1 与 pass^k 两个数，**对外只引用 pass^k**；
- `compare` 支持 `scalar / oneof / rows / set`；排名类问题常有并列第一，
  必须用 `oneof`，否则会随机假失败。

实测（2026-11-22，8 题 × 3 次）：pass^1 = 8/8，**pass^3 = 8/8**。

> 用例不是越多越好：第一版 8 题里有 3 题本身口径写错（漏 status 过滤、
> 客户数误用维表行数、排名题没处理并列），跑出来 37.5% —— 这正说明
> **黄金 SQL 必须与语义层口径对齐**，否则测的是评测者而不是产品。

## catalog 新鲜度（catalog 是生成物，会过期）

```
python -m plugins.nl2s.catalog_fresh                       # 全库体检
python -m plugins.nl2s.catalog_fresh --db excel_import --strict   # CI 门禁
```

catalog 由 e2s 在**导入那一刻**生成，之后不再更新；但 `stock-flow` 会用
`ALTER TABLE` 改真实表。catalog 过期时 nl2s 会把错的枚举当真（例如
`order_status` catalog 写 2 个值、真实库 7 个值），**不报错但答错**。

校验项：表缺失/新增、列缺失/新增（忽略 e2s 内部列 `_id`/`_imported_at`）、
枚举过期与**枚举不全**（只对 status/level/channel 这类低基数列，跳过
`refund_no`/`coupon_code` 等业务主键）。

实测（2026-11-22）：`excel_import` 有 1 张表、6 个列、4 处枚举过期/不全。


## 目录职责边界

| | e2s | nl2s |
|---|---|---|
| 读 Excel/CSV | ✅ | ❌ |
| 建表 / 灌数 | ✅ | ❌ |
| 生成 catalog | ✅ | 只读 |
| 自然语言 → SQL | ❌ | ✅ |
| 执行 SELECT | ❌ | ✅ |

`nl2s` 不解析 Excel，`e2s` 不生成 SQL，两边不复制对方逻辑。

## 收尾时修掉的问题

2026-11-21（网页导入 + 自学习知识库一批）：
局部重建 catalog 会把同库其它表的索引冲掉（merge_index）；
导入同名表 DROP 重建无预警（现预检预警 + 提交 409 二次确认）；
纠正后近似问题仍命中缓存（现按 SQL 指纹 + **同表族**整族暂停）；
learning 候选把表写成 `库名.表名` 被误判不存在（剥前缀归一化）；
看板面板在变量声明前引用导致 JS TDZ 整版渲染中断；
status_groups.paid 漏了字面量 `paid`（订单 3006 实证，评测 50 题失败）；
--check 的 tools 预算按全量 manifest 计算，与真实请求不符（改按可见清单）。

| # | 问题 | 性质 |
|---|---|---|
| 1 | `pluginlib.make_cli` 把 `BAD_PARAMS` 判成 exit 3 | 契约不符 |
| 2 | `nl2s/columns.py` 三段式标识符导致列名核对静默失效 | **静默错误** |
| 3 | `router.py` 决策 prompt 没说明 db 是库名 | 误判不调插件 |
| 4 | `test_router.py` 用 `TIERS` 断言档名（应为 `TIER_NAMES`）| 测试 bug |

第 2 条最危险：模型生成 `db`.`table`.`col` 三段式时，
正则把库名当表名、表名当列名，检查器返回「无问题」，错误 SQL 直接打到 MySQL 才报 1054。
已修复为三段式归约 + 循环到稳定 + 统一反引号形式，回归 7/7 通过。

## 与 ERP 的关系

订单状态追踪用的是 **nl2s 读查询**，不是新插件：

```
员工问「SO...001 到哪了」 → nl2s 查 04_fact_order + 10_fact_order_status_log → 回答
```

**不要**让 LLM 驱动状态变更（那是 ERP 的职责）。详见 `docs/order-incremental-design.md`。

如果要做主动推送，监控进程本身**不需要 LLM**，它只是定时增量查询。
## dml 插件：怎么写库

**写操作不接受自由 SQL。** LLM 只能选模板名 + 填参数。

```sql
UPDATE {db}.04_fact_order
   SET order_status = :to_status,                      ← 新值（模板 const 锁定）
       remark = CONCAT(COALESCE(remark,''), :audit_note) ← 自动审计备注
 WHERE order_id = :order_id                            ← 主键定位
   AND order_status = :expect_status                    ← 乐观锁
   AND is_deleted = 0                                   ← 业务过滤
```

### 数据怎么注入表里

只通过 `:param` 绑定注入，SQL 字符串永不拼接用户值。

| 段 | 谁决定 | LLM 能否改 |
|---|---|---|
| `{db}` | 调用方传，白名单校验 | 只能填库名 |
| SET 字段名 | 模板固化 | ❌ |
| `const` 值 | 模板锁定 | ❌ |
| WHERE 条件 | 模板固化 | ❌ |
| 自由值（remark/delta）| LLM 填，类型+长度+范围校验 | ✅ 只能填值 |

实测注入防护：

```
输入 '; DROP TABLE 04_fact_order; --
→ 作为 remark 参数 → 预演影响 1 行
→ 04_fact_order 行数 20，表完好
```

### WHERE 完整 = 乐观锁

实测两人同时发货：

```
用户A: 成功 affected=1
用户B: 拦截 AFFECTED_MISMATCH，实际 0 行，已回滚
最终: [(1, 'shipped', 'A发货')]   ← 没被覆盖
```

若 WHERE 只写 `WHERE id=1`，B 会**静默覆盖** A，不报任何错。

### 三层保护

1. **默认 `dry_run=true`** —— 首次只返回「会影响几行」
2. **影响行数校验** —— affected 必须等于 expect_affected，否则回滚
3. **审计表** —— 成功失败都留痕

### 现有模板（5 个）

| 模板 | SET | WHERE（含乐观锁）|
|---|---|---|
| `order_ship` | 状态=shipped + 审计备注 | order_id + **当前必须 paid** |
| `refund_finish` | 退款状态=completed | refund_id + **当前必须 approved** |
| `order_amount_adjust` | 优惠额增减 + 重算应付 | order_id + **优惠额=预期** + **状态=paid** |
| `order_remark_append` | 备注追加（不覆盖）| order_id + 未删除 |
| `customer_level_set` | 会员等级 | customer_id + **等级=预期** |

### 后期补模板

改 `plugins/dml/registries/tasks.json` → 跑 `python -m plugins.dml.lint` → 先预演再真写。

lint 会拦 10 类错误，实测 10/10 全拦住；插件每次加载模板也会自动再跑一遍。
详见 [dml/README.md](plugins/dml/README.md)。

## 迁移与复用

**换业务只改配置，换机器只改环境变量。** 完整清单见 [docs/接入新库.md](docs/接入新库.md)。

| 层 | 换业务要做什么 |
|---|---|
| 插件契约 / e2s / nl2s / guard / dml 机制 | 不用动 |
| **语义配置**（指标、维度、口径） | 复制 `data/semantics/_template.json` 改 | 
| 评测集 | 按新库重算黄金值 |

三条保障：

1. **配置校验** `python -m plugins.nl2s.semantics_lint` —— 拿语义配置和 catalog 对账，
   重新导入后字段改名会被直接报错，不会等到运行时 1054。
2. **库级隔离** —— nl2s 用的只读账号按库授权；新库不授权就查不到，这是有意的。
3. **数据截止日来自配置** —— `source.time_column` 决定「上月」的基准，不写死订单表。

已演练：`data/_drill/aftersale/`（售后工单，3 表）→ `data/semantics/demo_aftersale.json`
（5 指标 / 6 维度），**代码改动 0 行**，工单量 12 / 平均处理时长 162.3 / 完结率 83.33%。

## 会话记录

设计见 [docs/会话记录设计.md](docs/会话记录设计.md)：每轮 `turn_trace` + JSONL 冷存档 +
Markdown/JSONL 导出；失败轮次保留 SQL/错误码/纠错次数/模型版本，敏感字段脱敏。

## 测试

**唯一入口是 `run_all_tests.py`（套件数只在本节末尾的基线行给一次，数字以它输出为准）**：

```powershell
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
cd E:\dify实战\agent-plugins

& $PY run_all_tests.py                 # offline 组：不连库、不调 LLM，秒级
& $PY run_all_tests.py --db            # + 真实 MySQL 组
& $PY run_all_tests.py --all           # + 真实 LLM 组（有费用，验收才跑）
& $PY run_all_tests.py --json results/test_report.json   # 机器可读报告
```

单套件也能单独跑（排障用），例：

```powershell
& $PY -m plugins.dml.tests.test_dml          # 模板校验/参数/预演/写入/乐观锁
& $PY -m plugins.dml.lint                    # 模板静态校验
& $PY -m plugins.nl2s.tests.selftest_guard   # SQL 安全白名单
& $PY -m orchestrator.tests.test_contract_conformance  # 契约一致性（CLI/预算/分层）
& $PY -m tests.team.test_platform_p0_fixes   # 平台鉴权/缓存/审计/会话回归
& $PY -m tests.team.test_import_upload       # Excel 导入全链路（真 HTTP）
& $PY -m platform_app.tests.test_learning_brute  # 自学习暴力测试（22 条）
& $PY -m tests.unit.test_schema_store        # 知识块存储（跳过重算/旧块清理）
```

> 2026-11-25 基线：**offline 69 / offline+db 83 个套件**（全量 88；数字以
> run_all_tests.py 实际输出为准；2026-11-21 的 46 是当时的数字，已过时）。
> 同一天并行开发又会继续往 `run_all_tests.py` 里加套件（当天下午再跑已是
> offline 74 / offline+db 88 / 全量 93）——**这里的数字是快照，不是常量**，
> 别拿它当断言，跑一遍看输出。
> 历史文档里"7 个套件 / 29 项 / 24 项"等数字已过时，不要再用作文档验收基线。

## 继续扩充功能

新增插件/指标/业务库/API 前先读 [docs/扩展新功能模块.md](docs/扩展新功能模块.md)：
里面写了扩展点、必须同步修改的文件、以及当前**已知耦合热点**（不读会踩坑）。

想看这个项目在行业技术栈里处于什么位置、以及还有哪些缺口要补，读
[docs/高阶Agent框架技术栈与落地路线.md](docs/高阶Agent框架技术栈与落地路线.md)：
行业三层（Runtime / Framework / Harness）对照、已落地设计的代码位置与实测数字、分阶段落地清单。
注：R1（e2s 保护表）已修完（见 `plugins/e2s/tests/test_protected_tables.py`）；
缓存以 `platform_app/qcache.py` 源码为准：**两层匹配（SQL 指纹 + 同义归一），零模糊**
（模糊匹配层已删除——它是唯一误命中来源，实测正确率仅 10%）；`platform_app/KNOWLEDGE_CACHE.md`
的模糊匹配描述已过时。报告清单见 [docs/INDEX.md](docs/INDEX.md)。
P1-0 表结构知识 RAG 已落地：六段式红线文档 → 重叠切块入向量库 → 检索注入 SQL prompt，
详见 `plugins/nl2s/schema_rag.py` 与文档 P1-0 节；依赖 `numpy`（用 Anaconda Python 跑）。


> 验收基线只认 `run_all_tests.py` 的当次输出（2026-11-25：offline 69 / offline+db 83 全绿）。
> 本文任何位置出现的具体套件数若与它冲突，以它为准。