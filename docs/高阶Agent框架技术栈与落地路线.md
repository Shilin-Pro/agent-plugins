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
| L3 上下文与提示 | prompt 瘦身、检索拼装 | 8843 → 6538 → **1753 字符**（原始 schema 的 20%） |
| L4 编排与运行时 | loop / graph / 断点 | `agent_loop.py`：3 步 + 1 总结，硬上限 5 |
| L5 工具执行 | 权限、沙箱、幂等、超时 | 只读账号（DB 层保证）+ `dml` 模板 + `dry_run` + 乐观锁 + 审计 |
| L6 状态与记忆 | 短期 / 会话 / 长期 | 三层缓存（归一化 → 精确 → 模糊 0.82）；`turn_trace` + JSONL 冷存档 |
| 横切 | 可观测 / 评测 | `audit` 表 14 处调用点；200 题评测 + 46 套件回归 |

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

### 2.6 记忆与缓存：缓存 SQL，不缓存结果

- 位置：`platform_app/KNOWLEDGE_CACHE.md`、`platform_app/learning.py`
- 三层：归一化 → 精确（`question_norm` 相等）→ 模糊（长度差 ≤4 且相似度 ≥0.82）→ 未命中走 LLM 并自动采集
- 数字：完整链路 10~12s，精确命中 0.14~0.45s，模糊命中 0.12~0.14s，**约 27 倍**
- 防误伤：长度差 >4 直接跳过；「有多少个客户」不会命中「每个城市多少订单」
- 防假 SQL：拒绝 `<str>` 占位符、必须含 SELECT、入库前过 guard；命中执行失败即 `stale=1` 并回退
- 自学习闭环：纠错 → 联合学习 → ≤2 轮澄清 → 知识候选 → boss/ops 审批 → 写向量库 + 暂停同表族缓存
- **一句话**：缓存的是"怎么查"而不是"查到什么"，数据变了结果自然跟着变。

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

### P0-1 保护 stock-flow 表，避免重导入 DROP

- **问题**（审计 R1，P0 设计）：`03_dim_product` 同时是 e2s 导入目标、stock-flow 状态机主表、dml 写目标；一次 e2s 重导入会 DROP 掉库存状态
- **做什么**：e2s 增 `E2S_PROTECTED_TABLES`（默认保护 stock-flow 表），需显式 `overwrite=true` 才重建；stock-flow 用迁移脚本拥有 schema（UNIQUE(product_id) / KEY(status)）
- **验收**：跑一次 e2s 重导入后，stock-flow 的库存数量与状态行不变；新增 `plugins.e2s.tests.test_e2s_safety` 用例

### P0-2 把"自测 100%"换成可信的评测基线

- **问题**：README 自己声明 200 题是回归集，不是客户验收集，不能对外承诺准确率；真实 LLM 复跑曾因账户 HTTP 402 失败
- **做什么**：
  1. 建 `data/eval/<db>/golden_cases.jsonl`，问法来自真实会话（不是自己编的），每条带独立 SQL 算出的黄金值
  2. 引入 **pass^k**：同一题重复跑 k 次（建议 k=3），只有 k 次都对才算通过；现在的 9/9 稳定性可以升级成这个口径
  3. CI 门禁：`run_all_tests.py --all` 不通过禁止部署；评测通过率下降 >3 个点报警
- **验收**：报告里同时给出"回归集 200 题"和"真实问法集 N 题"两套数字，不混用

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

- [ ] `python -m orchestrator.main --check` 的 tools token 在预算内，且 `within_budget=true`
- [ ] `python -m plugins.nl2s.semantics_lint` 通过（改语义配置后必跑）
- [ ] `python -m plugins.dml.lint` 通过（改写模板后必跑）
- [ ] `python run_all_tests.py --db --json results/test_report.json` 全绿
- [ ] `python -m plugins.nl2s.tests.eval_metrics_200 --json results/metrics_eval_200.json` 三率 100%
- [ ] 真实问法集 pass^k 报告已生成（P0-2）
- [ ] e2s 重导入后 stock-flow 数据完好（P0-1）
- [ ] 闸门落库且重启后待确认卡片仍可操作：`selftest_gate_persist.py`
- [ ] 公网部署前：`PLATFORM_DEMO_LOGIN=0`、只读账号、`DML_ALLOWED_DBS` 白名单、HTTPS

---

## 6. 一句话总结

**高阶 Agent 框架的竞争点早已不是模型智商，而是 harness 与 runtime 的工程纪律：能用确定性代码表达的步骤就别交给 Agent，能给一个 Agent 加好上下文就别拆成团队，能先量化验收就别先追自主性。**

对照本项目：你缺的不是"再学一个框架"，而是把 R1/R2/R3 这三个审计已标出的缺口清掉，再把评测口径从"自测 100%"升级成"真实流量 pass^k"。
