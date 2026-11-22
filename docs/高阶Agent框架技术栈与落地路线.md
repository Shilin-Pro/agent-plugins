# 高阶 Agent 框架技术栈与落地路线

> 来源文章：CSDN《2026年Agent学习路线图：7个GitHub顶级开源项目全解析》
> 整理时间：2026-11-22
> 定位：把那篇"资源清单"翻译成 `agent-plugins` 的**可执行实施清单**。行业结论只作方向参考，所有硬数字一律以本项目实测为准。

---

## 0. 先说实话：那篇文章给了什么、没给什么

文章主体是 6 个 GitHub 仓库的推荐（标题写 7 个，正文实际列到 Ed Donner 的 6 周课程），外加一段大模型学习资料引流。它给的是**入口**，不是**方案**：

| 项目 | 文章说的价值 | 对本项目真正的用处 |
|---|---|---|
| `datawhalechina/hello-agents` | 手搓框架，理解 ReAct / Plan-and-Solve / Reflection | 对照 `orchestrator/agent_loop.py`，解释"我们为什么只做 ReAct 不做 Plan-and-Solve" |
| `ashishpatel26/500-AI-Agents-Projects` | 500+ 落地案例，按医疗/金融/教育/DevOps 分类 | 找场景，不找代码。本项目 ChatBI 本身就是其中一个类别 |
| `NirDiamant/GenAI_Agents` | 40+ Notebook，LangGraph 多智能体、MCP | 抄**模式**，不要抄框架。见 §4 P2 |
| `huggingface/agents-course` | Code Agents / smolagents：让模型写 Python 而不是输出 JSON | 思路可借鉴；本项目的答案不是"放开代码执行"，而是 `dml` 模板 + 语义层 |
| `microsoft/ai-agents-for-beginners` | Semantic Kernel + AutoGen，企业级模式 | 注意生态变动：AutoGen 与 Semantic Kernel 已合并为 Microsoft Agent Framework，新项目别再把 AutoGen 当长期底座 |
| `ed-donner/agents` | 6 周，横评 OpenAI Agents SDK / CrewAI / LangGraph / AutoGen + MCP | 选型参考；本项目的结论见 §3 |

**一句话**：文章解决"去哪学"，不解决"怎么落地"；落地要靠分层、边界、评测三件事，这三件事本项目已经做了一半。

---

## 1. 技术栈分层：行业术语 ↔ 你的代码

### 1.1 三层视角（Runtime / Framework / Harness）

2025—2026 年行业内比较有解释力的划分。关键判断是：**模型在每一层都一样，变的是"谁决定下一步"和"崩了以后什么能活下来"**。

| 层 | 行业定义 | 本项目对应 | 现状 |
|---|---|---|---|
| **Runtime**（运行时） | 持久执行、流式、人机回环、状态持久化 | `platform_app/server.py` + `platform_app/gate.py` + `orchestrator/dispatch.py` | ✅ 闸门已落库；进程内状态仍是单机（R5） |
| **Framework**（框架） | Agent / Tool 抽象 + 那个 loop | `orchestrator/agent_loop.py` + `router.py` + `pluginlib/` | ✅ 契约 v2 + 预算循环；observation 按插件名写死（R2） |
| **Harness**（承载层） | 预置工具、提示、子 Agent、技能、钩子、上限 | `contract/plugin_protocol.md` + `data/semantics/` + `data/catalog/` + 缓存 | ✅ 语义层/缓存/上限都在；口径双源（R1 审计）、业务词写进编排层（R3） |

> 你项目里的 `orchestrator` 目录，行业叫 **harness + framework 的混合体**；`platform_app` 那层才是 runtime。简历/分享里说"自研 ChatBI harness"是准确的。

### 1.2 六层工程视角（用于查漏）

| 层 | 内容 | 本项目落点 |
|---|---|---|
| L1 模型服务 | 闭源 API / 本地推理 | `orchestrator/llm.py`（DeepSeek 官方，可切 Ollama）；`LLM_ENABLE_THINKING=0` |
| L2 数据与检索 | 向量库 / BM25 / re-rank | `data/catalog/<db>/_index.json` 选表；`data/kb/kb.sqlite` 的 `schema_chunk` 向量块 |
| L3 上下文与提示 | prompt 瘦身、检索拼装 | 8843 → **2000 字符**（MAX_PROMPT_CHARS 硬上限，常态满载；原始 schema 8699 字符的 23%） |
| L4 编排与运行时 | loop / graph / 断点 | `agent_loop.py`：3 步 + 1 总结，硬上限 5 |
| L5 工具执行 | 权限、沙箱、幂等、超时 | 只读账号（DB 层保证）+ `dml` 模板 + `dry_run` + 乐观锁 + 审计 |
| L6 状态与记忆 | 短期 / 会话 / 长期 | 三层缓存（SQL 指纹 → 原始归一精确 → 同义归一精确，**零模糊**）；`turn_trace` + JSONL 冷存档 |
| 横切 | 可观测 / 评测 | `audit` 表 **32 处**调用点；200 题回归集 + **54 套件**回归 + 真实问法集 pass^3 = 8/8 |

### 1.3 一个必须纠正的认知

**工具不是模型执行的。** LLM 只负责"选哪个工具、参数填什么"，真正执行动作的是你的运行环境。所以权限、沙箱、幂等、超时、审计全部落在 **L5 + Runtime**，不写在提示词里。

本项目的做法正是这个原则的范例：查数用数据库只读账号（`README.md:178-186`），"只读是数据库层保证的，不是靠 SQL 关键字黑名单"；写操作走固化模板 + 人工闸门（`gate.py:43-50`）。

---

## 2. 实现思路：六个已经落地的"高阶"设计

每一条都给**代码位置 + 数字 + 通俗解释**。这些不是理论，是你项目里跑着的东西。

### 2.1 工具面要小，不是工具要多

- 位置：`contract/plugin_protocol.md:33-65`（manifest 硬约束）、`orchestrator/router.py` 分级瘦身
- 数字：`summary ≤ 60 字`，`when_to_use/when_not_to_use ≤ 40 字`；模型可见 3 插件 **313 token**，预算 **360**；4 插件预算 420（300 + 60×(n-2)）
- `e2s` 因为路径参数对话里给不出来，直接从 tools 里隐藏（`"expose_to_llm": false`）
- **一句话**：工具描述每次请求都进上下文，多一个工具就是多一份固定税；能不暴露的就不暴露。

### 2.2 确定性优先：能用代码算的，别交给模型

- 位置：`plugins/nl2s/metrics.py`、`data/semantics/<db>.json`、`README.md:227-299`
- 数字：8 个指标 / 8 个维度，命中指标路径 `gen_ms = 0`、**0 次 LLM 调用**；首次 ~1.0s，热路径 **~61ms**（子进程 1139ms → 进程内 2ms）
- 不支持的问法（上季度、平均销售额、极值、无该维度）**明确拒绝后回退**，不猜数
- **一句话**：Agent 的价值在"处理不确定性"，把确定性部分抽成代码，既省钱又不会悄悄算错。

### 2.3 上下文工程：切分不是省 token，是修正确性

- 位置：`README.md:220-225`、审计 `03-nl2s-semantics.md`
- 数字：本地 `qwen3.5:4b` 在 `num_ctx=4096` 下，8843 字符 schema **只进去 2050 token，截断 65%**，模型编造了不存在的 `c.city_name`（真实列名 `city`）；切到 1753 字符后完整进 context
- 选表走 BM25，**平均 0.5ms，最慢 5.6ms，Top3 命中 14/14**，不调 LLM
- **一句话**：上下文塞满了模型就开始瞎编；先把事实切小、切准，再谈推理能力。

### 2.4 ReAct 循环要有硬预算，不能靠提示词自我约束

- 位置：`orchestrator/agent_loop.py:51-55, 165-224, 225-263`
- 关键代码：

```python
MAX_STEPS = 3              # agent_loop.py:51
HARD_MAX_STEPS = 5         # agent_loop.py:52  防止 env 写成 100
PER_CALL_TIMEOUT_S = 45    # agent_loop.py:53
OBS_MAX_ROWS = 20          # agent_loop.py:54  喂回模型的样本行数
OBS_MAX_CHARS = 4000       # agent_loop.py:55  单条观察上限
```

- 设计取舍（注释 `agent_loop.py:16-29`）：现有业务只需 2 步，3 步留 1 次给"工具报错换写法"；4 步会让 P95 翻倍；**记录撞上限比例 `stopped_by="budget"`，持续超过 10% 才考虑调到 4**
- `observation()`（`:89-126`）把信封压成"列名 + 前 20 行 + 总行数 + 截断标记"，超过 4000 字符再降到 3 行，最后干脆只留 `row_count`
- 其他硬约束：未注册工具不执行，把可用清单喂回（算一步）；一次只执行第一个 `tool_call`；工具失败当观察喂回，不抛异常
- **一句话**：循环是"有上限的重复"，上限必须写在代码里，且要用数据决定是否放宽。

### 2.5 写操作：模板 + 预演 + 乐观锁 + 落库闸门

- 位置：`platform_app/gate.py:43-50, 91-116, 136-156`、`plugins/dml/executor.py`、`README.md:366-432`
- `WRITE_PLUGINS = {"dml", "e2s", "kb"}`，`CONFIRM_EXEMPT_MODES` 让 `e2s:inspect`、`kb:search/status` 免确认（`gate.py:44-50`）
- 闸门状态机：`PENDING → EXECUTING → SUCCEEDED / FAILED`，另有 `CANCELLED / EXPIRED`；TTL = 600 秒（`gate.py:26-35, 53`）
- `claim()` 用 `UPDATE ... WHERE id=? AND status='PENDING' AND expires_at>?`，`rowcount==1` 才执行——两人同时点确认也只跑一次（`gate.py:136-156`）
- 实测：注入 `'; DROP TABLE 04_fact_order; --` 作为 remark 参数 → 影响 1 行，表 20 行完好；两人同时发货 → A 成功 affected=1，B 被 `AFFECTED_MISMATCH` 拦截回滚
- **一句话**：不可逆动作不交给模型自主决定，闸门要落库、要原子抢占、要留痕。

### 2.6 记忆与缓存：三层零误判，宁可慢不可错

- 位置：`platform_app/qcache.py`（**以源码为准**）、`platform_app/learning.py`
  - ⚠️ `platform_app/KNOWLEDGE_CACHE.md` 是**过时文档**：它写的"模糊匹配相似度 ≥0.82 / 27 倍"已被源码删除。以 `qcache.py` 模块注释为准。
- **实际三层**（`qcache.py:7-39, 342-380`）：
  1. SQL 指纹精确（`sql_fingerprint()`：抹掉反引号/空白/大小写/`AS 别名`/句尾 LIMIT，取 SHA1 前 16 位）
  2. 同义归一精确（`normalize_syn()`：只抽实体 + 是否问数量 + 是否问排序 + **具体值** + 时间值，与语序无关）
  3. 原始归一精确（`normalize()`：去标点 + 去口语词）
  - 不命中 → 走 LLM。**没有任何模糊匹配**。
- 为什么删掉模糊匹配（`qcache.py:17-38` 实测）：相似度 ≥0.82 的 10 题正确率仅 **10%**，5 题误命中；「一共有多少个订单」命中了「有多少个客户」的 SQL，返回 18（品牌数）当订单数。对比五方案：相似度 10% / 相似度+实体校验 60% / **LLM rerank 50% 且 2883ms** / SQL 能力对齐 40% / 同义归一+精确 **80% 且 <1ms**。rerank 是为"文档相关性"训练的，不是为"是不是同一条 SQL"训练的。
- 关键判断：**漏命中只是慢，误命中是给错答案**。用户看到错误数字且浑然不觉，比慢 7 秒严重得多。
- 防护：`cache_eligible()`（`qcache.py:152-183`）在沉淀前拦掉"能跑但口径不对"的 SQL（销量问题没事实表 / 相对时间没锚定到数据截止日）；按 `data_version`（catalog `_index.json` 的 mtime+size）和 scope（角色）隔离，升级后老模式不命中、自动重建
- 自学习闭环：纠错 → 联合学习 → ≤2 轮澄清 → 知识候选 → boss/ops 审批 → 写向量库 + 暂停同表族缓存（`platform_app/learning.py:1-17`）
- **一句话**：缓存的是"怎么查"而不是"查到什么"；匹配必须零误判，宁可慢 7 秒，不可给一个用户浑然不觉的错数字。

---

### 2.7 读源码后必须补记的四个设计（之前只有文档二手描述）

2026-11-22 通读源码后确认，以下设计才是当前真实行为：

1. **规则前置路由比 LLM 决策更常用**（`orchestrator/route.py`）。`pick_plugin()` 只选插件、`fill_params()` 只填参数，两阶段分开是为了观测上区分"选错插件"和"填错参数"。取数意图靠 `_QUERY_SIGNAL` + `_ENTITY` 双命中；写操作只路由"目标值 + 当前值都能从句子里确定"的场景——「把订单3001发货」不路由（不知道 expect_status），宁可多花 3.7 秒让 LLM 判断。多步问句（`looks_multi_step`：先…再/分别/对比）会主动让给工具循环，因为规则是贪心的，会把整句吞成一次查询只答半句。

2. **PII 脱敏在"数据出内网"的最后一公里**（`orchestrator/pii.py`）。按列名判断（phone/idcard/email/address/bank/secret/name 七类），不猜内容（猜内容会误伤 `product_name`）。`router._shrink()` 在拼总结 prompt 前脱敏，`render.py` 直接渲染给用户的表格**不脱敏**——那是用户自己的数据。分析链路 `orchestrator/analysis.py` 用 raw envelope 但先过 `pii.mask_rows`，避免 brief 版把 SQL 压成 `<str>` 让模型瞎猜。

3. **熔断状态必须跨模块共享**（`orchestrator/llm.py:56-82`）。hop1、SQL 生成、e2s 类型推断调的是同一个云端服务，熔断状态不互通就会"hop1 秒挂，SQL 生成还在各自干等 60s"。所以优先加载 `excel2mysql/llm_breaker.py` 的共享 CLOSED/OPEN/HALF_OPEN 三态，加载失败才退化到进程内计数。

4. **DB 层双重只读**（`plugins/nl2s/db.py`、`guard.py`）。除了只读账号，`db.py` 连接后还 `SET SESSION TRANSACTION READ ONLY`；`guard_sql()` 的库白名单 `check_scope()` 是审计 P1 #4 后加的——纯黑名单挡得住 `DROP`，挡不住 `SELECT * FROM other_db.salary` 这种"合法的读、读错了库"。

---

## 3. 框架选型结论（不用再纠结）

| 约束 | 选型 | 本项目是否适用 |
|---|---|---|
| 流程有明确分支、需可审计与断点 | LangGraph / MAF Workflow | 本项目用自研 loop + 契约就够了，不必背图抽象 |
| 快速验证多角色协作 | CrewAI | 不适用：本项目是单 orchestrator + 能力插件 |
| 需确定性流程 + LLM 混合 | Microsoft Agent Framework | 新项目可以考虑；已有 AutoGen 的要评估迁移 |
| 只想要薄一层、绑定 OpenAI | OpenAI Agents SDK | 本项目用 DeepSeek，原生 function calling 已可用，不需要 |
| 核心是检索 + 轻动作 | LlamaIndex Workflows | 与本项目 nl2s 类似，但本项目语义层更可控 |
| 简单 LLM 包一层重试 | **不用框架** | 本项目 0 跳路径就是这么做的 |

**多智能体的判断**：行业公开资料普遍提示"协调税"——团队 token 成本明显高于单 Agent，质量提升不稳定；只读、可并行的活儿（多头研究、独立审计）才值得拆，紧耦合共享状态的任务反而退化。

本项目的正确的形态是：**一个 orchestrator 按需派生只读子能力**，而不是固定角色团队。触发拆分的条件建议设为：工具重叠超过约 10 个，或任务域明显分立且可并行。当前 4 个插件、3 步预算，远未到这条线。**先别做多智能体。**

---

## 4. 落地路线：接下来具体补什么

按优先级排。每条都给"做什么 / 改哪里 / 怎么验收"。P0 是审计里已经标红的设计风险，建议先清。

### ~~P0-1 保护 stock-flow 表，避免重导入 DROP~~ ✅ 已完成

- **状态更新（2026-11-22 读源码确认）**：这条已经修好了，**不要再做一遍**。
- 实现位置：`plugins/e2s/plugin.py:52-84` 定义 `DEFAULT_PROTECTED_TABLES = ("03_dim_product",)` 与 `protected_tables()`；`pluginlib/envelope.py:13-14` 登记 `TABLE_PROTECTED` 错误码；显式 `overwrite=true` 才允许 DROP。
- 回归：`plugins/e2s/tests/test_protected_tables.py` 共 8 条用例——保护生效、默认清单、显式覆盖、非保护表可导入、环境变量增删、`none` 显式关闭、inspect 不受影响、错误码已登记。
- 仍需人工确认的一点：stock-flow 是否已有自己的 schema 迁移脚本（UNIQUE(product_id) / KEY(status)），避免两边同时声明 schema 所有权。

### ~~P0-2 把"自测 100%"换成可信的评测基线~~ ✅ 已完成（2026-11-22）

- **实现位置**：`plugins/nl2s/tests/eval_golden.py`（pass^k 评测器）+ `data/eval/excel_import/golden_cases.jsonl`（8 条真实问法）
- **口径**：同一题跑 k 次（默认 3），k 次全对才算通过；单次对、k 次不对标成 `flaky`
- **compare 模式**：`scalar / oneof / rows / set`；排名题必须用 `oneof`（存在并列第一时单值比较必然抖动）
- **CI 门禁**：`python -m plugins.nl2s.tests.eval_golden --k 3 --strict --min-rate 1.0`
- **实测**：pass^1 = 8/8，**pass^3 = 8/8**（报告 `results/golden_k3.json`）

> 建用例过程本身有价值：第一版 8 题跑出 **37.5%**，查下来是**用例错**而不是产品错
> ——漏了 `status_groups` 状态过滤、客户数误用维表行数、排名题没处理并列。
> 修正后 100%。这说明黄金 SQL 必须与语义层口径对齐，否则测的是评测者。
- 剩余：把问法换成**真实会话记录**（当前是照着语义层写的真实风格问法），并扩充到 20+ 条覆盖多表 JOIN、时间范围、退款场景。

### P0-3 catalog 新鲜度：catalog 是生成物，会过期（2026-11-22 新增，比 R1 更该先修）

- **问题（实测）**：`data/catalog/<db>/*.md` 由 e2s 在导入那一刻生成，之后**不再更新**；
  但 stock-flow 会用 `ALTER TABLE` 改真实表。catalog 却是 nl2s 选表 / `check_tables` /
  `check_columns` 的**权威白名单**。catalog 过期时模型按错的枚举回答，**不报错但答错**：
  - `04_fact_order.order_status`：catalog 写 `completed/cancelled`（2 值），真实库 **7 值**
    （还有 shipped / paid / refunded / pending_payment / closed）
  - `03_dim_product.status`：catalog 写 `on_sale/off_shelf`（2 态），stock-flow 改成三态
    （producing / on_sale / sold）
  - 另有 `06_fact_payment.pay_status`、`08_fact_refund.refund_status` 同类问题
- **为什么 R1（口径双源）救不了它**：R1 是"两个源都写对但重复"；这里是**一个源已经错了**，
  而且错的正是程序做校验时用的那个。
- **已做**：`plugins/nl2s/catalog_fresh.py` —— 对照 `information_schema` 与真实
  `SELECT DISTINCT` 校验表/列/枚举；识别「枚举过期」与「枚举不全」；忽略 e2s 内部列
  （`_id`/`_imported_at`）与业务主键（`refund_no`/`coupon_code`）。
  跑法：`python -m plugins.nl2s.catalog_fresh --strict`（默认进程返回 0，`--strict` 才非零）。
- **剩余（重要，别以为已经修完）**：4 处漂移**仍在**。我试过用
  `catalog.generate(...)` 重建 catalog，结果更糟——枚举还是旧的，还混进了
  `t1_header_noise` 这类测试残留表，已回滚。

  **根因不是"忘了重建"，而是 catalog 的「取值」列从来不是完整枚举**：
  它来自样例值 / LLM 描述，不是 `SELECT DISTINCT`。所以"重建 catalog"治不了
  这个病，必须二选一：

  1. **改生成器**：让 e2s 在写 `取值` 时对低基数列（status/level/channel…）
     真的执行一次 `SELECT DISTINCT ... LIMIT 50` 写进去——一次性投入，
     以后自动正确（推荐）；
  2. **改消费方**：nl2s 在回答"有哪些状态/某状态有多少"时，不信 catalog 的
     枚举，改为实时查库。

  在那之前，`catalog_fresh --strict` 只应作为**观察项**（能跑、看得见），
  不要打开成 CI 门禁——否则永远是红的。
- **状态**：校验器 ✅ 已完成；漂移修复 ⬜ 未做（需要动 e2s 生成器或用例）。

### P1-0 表结构知识 RAG（六段式红线 → 向量库 → 检索注入）✅ 已落地

借鉴用户提供的 RAG 知识库文档格式（表名/业务描述/字段/业务规则/表间关联/
核心红线/常用查询示例），把这套「红线 + 正反例」的最强 few-shot 做成可复用管线：

- **生成器** `plugins/nl2s/schema_rag.py:generate_db_docs()`：从真实
  `data/catalog/*.md` + `data/semantics/*.json` 生成六段式文档，**零编造**——
  表名/字段/状态口径全部搬运自真实 schema，不调 LLM 自由发挥；
  `lint_doc()` 校验每个反引号引用都能在 catalog/semantics 找到。
  excel_import 实测 10 份文档，**lint 0 问题**。
- **重叠切块** `schema_rag.chunk_overlap()`：相邻块重复尾部 160 字符（整行回退，
  不切碎行）。因红线/正反例常跨块（"必须用 subtotal" + "绝不能用 pay_amount"
  分在两行），零重叠会把它们切开，检索只命中一半。
- **入库** `schema_rag.ingest()`：复用 `kb.kbcore` 的 KBStore/embedder，
  父段 1200 / 子段 300，hash 幂等（重复入库全跳过）。实测 10 份 → 44 块，
  全部带向量。跑法：
  `python -c "from plugins.nl2s import schema_rag as s; from plugins.kb.kbcore import kbstore,embedder; st=kbstore.KBStore(); s.ingest('excel_import',st,embedder.embed); st.close()"`
- **检索注入** `schema_rag.retrieve()` → `plugin.py` 阶段 b0b：
  命中转 glossary_hits 格式，走 `prompt_builder._header()` 现成注入口，
  与 FAQ 层同样的异常隔离（RAG 挂了不影响主链路）。开关
  `NL2S_SCHEMARAG=0` 可关，`NL2S_SCHEMARAG_BUDGET` 控预算。

**Prompt 预算上调（关键决策）**：`MAX_PROMPT_CHARS` 从 2000 提到 6000
（可用 `NL2S_MAX_PROMPT_CHARS` 覆盖）。理由：2000 是本地 qwen3.5:4b /
num_ctx=4096 时代的约束，当前 SQL 生成已切云端 deepseek-flash（64K+）。
旧的 2000 下规则头就占 1185，注入任何检索知识都会把表结构挤到
`truncated`，`paid_amount` 字段消失——从"省 token"反噬成"看不见字段→编造列名"。
实测提到 6000 后：单表 + 3 条检索知识仅 2700 字符、`render_mode=full`、
字段全在；多表题从 2000 截断变 4067 full。

**验收**：`python -m plugins.nl2s.tests.selftest_schema_rag`（15 条全过，
fake embedder 全离线）；已注册进 `run_all_tests.py`。

### P1-1 让工具循环看得见 kb 的结果（审计 R2）

- **问题**：`agent_loop.py` 的 `observation()` 只认 `rows`，`_shrink` 不裁剪 `hits`（40 条原样进 prompt）——第 4 个插件 kb 在工具循环里模型看不到检索内容
- **做什么**：manifest 增加 `returns.fields` / `data_view` 声明；`observation()` 按声明投影，kb 返回 `hits` 的前 5 条 + total，nl2s 仍走 `rows`
- **位置**：`orchestrator/agent_loop.py:89-126`、`plugins/*/manifest.json`
- **验收**：新增一条多源题（指标 + 口径文档），loop 第 2 步能正确引用 kb 返回内容

### P1-2 统一参数校验口径（审计 R3）

- **问题**：`pluginlib.validate` 不递归校验 `object`；`router._coerce_params` 另有一套类型分支
- **做什么**：统一到 `pluginlib`（coerce 模式），删 router 类型分支；补 object 递归用例
- **验收**：`test_contract_conformance` 增加 object 嵌套参数用例

### P1-3 业务词从编排层拆出去（审计 R3）

- **问题**：`orchestrator/route.py` 写了订单实体词、状态枚举、会员等级、dml 模板名与正则，与"编排层不含业务规则"的宣称不符；换业务要改 7 处
- **做什么**：拆到 `data/business/<db>.json`，与 `data/semantics/<db>.json` 同源；口径唯一源保持 `data/semantics`，禁止第二份
- **验收**：换一个业务库时，编排层代码改动 = 0（demo_aftersale 已验证语义层做到这点）

### P2-1 MCP 化：先做能力增强，别碰 A2A

- **方向**：MCP 解决 Agent ↔ 工具/数据的 N×M 集成，A2A 解决 Agent ↔ Agent 通信。本项目当前是"单 orchestrator + 本地插件"，**只需要 MCP，不需要 A2A**
- **做什么**：把 4 个插件的 `manifest.json` 映射成 MCP Server 的 `tools/list` + `tools/call`：
  - `manifest.name/summary/params` → tool schema（保持 60/40/40 字上限）
  - `run(params, ctx) -> envelope` → MCP tool 返回值，`error.code` 原样保留
  - 网关层做认证与 RBAC（MCP 协议本身不决定"谁能做什么"）
- **验收**：用一个外部 Agent（如 Claude Desktop）通过 MCP 调 `nl2s`，信封与 CLI 调用一致；`tests/team/test_gateway_contract.py` 扩一条 MCP 通道用例
- **注意**：不要因为上 MCP 就把契约 v2 §10 的 6 条隐式约定丢掉——换 harness 仍要复刻（`contract/plugin_protocol.md:227-239`）

### P2-2 补齐可观测四件套

| 告警 | 阈值（行业建议，可按本项目调整） | 本项目落点 |
|---|---|---|
| 迭代上限命中 | `stopped_by="budget"` 占比 >10% 才调 4 步 | `agent_loop.py:151, 243-245` |
| 工具错误率 | 1 小时内 >2%，连续 3 次失败熔断 | `dispatch.py` 错误信封 |
| Schema 校验失败率 | >1%（漂移的早期信号） | `pluginlib.validate` |
| Eval 通过率 / p95 延迟 | 下降 >3 点 / 无流量变化时断崖 | P0-2 的评测集 |

- trace 结构建议 session → trace → span 三级；本项目已有 `turn_trace` + `audit` + `cache_event`，缺的是统一 span id

### P3 灰度与回滚先于新功能

- 顺序：shadow（影子跑不执行写）→ canary（5% 流量 + 确定性兜底）→ 逐步放量
- prompt / 工具 / 模型全部版本化，支持原子回滚
- 写操作继续保持"默认 `dry_run=true`"和人工闸门，不要因为评测好了就关掉

### 不要做的事

- ❌ 不要为了"高阶"上多智能体团队（当前工具数和任务耦合度都不够）
- ❌ 不要让模型直接写 Python 或自由 SQL 执行写操作（`dml` 模板机制的存在就是这个理由）
- ❌ 不要把新业务规则继续加进 `orchestrator/route.py`
- ❌ 不要拿 200 题自测集的数字对外承诺准确率

---

## 5. 验收清单（可直接打勾）

- [x] `python -m orchestrator.main --check`：313 token / 预算 360，`within_budget=true`
- [ ] `python -m plugins.nl2s.semantics_lint` 通过（改语义配置后必跑）
- [ ] `python -m plugins.dml.lint` 通过（改写模板后必跑）
- [x] `python run_all_tests.py --db` 全绿（54/54，2026-11-22）
- [x] `python -m plugins.nl2s.tests.eval_metrics_200` 三率 100/100/100
- [x] 真实问法集 pass^k 报告已生成：`results/golden_k3.json`（pass^3 = 8/8）
- [ ] catalog 与真实库一致：校验器已就绪（`catalog_fresh`），**漂移未修**（4 处枚举，需改 e2s 生成器）
- [x] e2s 重导入后 stock-flow 数据完好（P0-1）：`test_protected_tables` 8 条
- [ ] 闸门落库且重启后待确认卡片仍可操作：`selftest_gate_persist.py`
- [ ] 公网部署前：`PLATFORM_DEMO_LOGIN=0`、只读账号、`DML_ALLOWED_DBS` 白名单、HTTPS

---

## 6. 一句话总结

**高阶 Agent 框架的竞争点早已不是模型智商，而是 harness 与 runtime 的工程纪律：能用确定性代码表达的步骤就别交给 Agent，能给一个 Agent 加好上下文就别拆成团队，能先量化验收就别先追自主性。**

对照本项目：你缺的不是"再学一个框架"，而是把 R1/R2/R3 这三个审计已标出的缺口清掉，再把评测口径从"自测 100%"升级成"真实流量 pass^k"。
