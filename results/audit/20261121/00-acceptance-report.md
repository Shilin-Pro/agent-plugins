# 00 · 严格验收报告（2026-11-21）

> 验收对象：`E:\dify实战\agent-plugins`（产品主线）+ 其依赖/外围模块
> 验收方式：6 个领域专家只读审查 + 黑盒 QA 100 例 + 全量自动化回归 + 修复后复测
> 判定口径：**只认代码、命令输出与可复现证据**；不认 README 里的自我评价。

---

## 0. 验收结论（先看这个）

| 维度 | 结论 | 证据 |
|---|---|---|
| **当前可用性** | ✅ 可用于演示 / 小范围内网试用 | `run_all_tests.py --db` **38/38 套件通过**；QA 100 例发现 6 缺陷，**全部修复并复测通过** |
| **数据正确性** | ✅ 已堵住"看起来对的错数字"主通道 | 新增指标静默错误回归 **94 条**；200 题评测 100%/100%/100%；截断/时间/冲突过滤均已显式化 |
| **安全性** | 🟡 演示/内网可接受，公网需按 §6 加固 | 修复了 KB 写越权、缓存跨库、网关 Cookie 绕过、演示登录劫持、审计不可归因、锁定 DoS 等 |
| **可扩展性** | 🟡 机制在，但"零改动加插件/换业务"不成立 | 新增插件实际需动 6~8 个文件；换业务 7 处；详见 §3 与 `docs/扩展新功能模块.md` |
| **可交付性** | 🟡 代码质量达标，但有 9 项遗留风险 | 见 §4；无阻塞性 bug，但有多实例/依赖治理/测试写真实库等工程债 |
| **回归基线** | ✅ 新增 4 个回归套件锁住本轮修复 | 契约一致性 7 条、平台 P0 14 条、指标安全 94 条、e2s 安全 4 条 |

**一句话**：**产品现在能稳定演示和试用，本轮的 P0/P1 缺陷已修并锁了回归；要"继续扩充功能模块"，先按 `docs/扩展新功能模块.md` 的扩展点做，不要往编排层的业务词表里继续加规则。**

> ⚠️ 本轮修复后**真实 LLM 复跑失败于外部账户余额不足（HTTP 402）**，这是环境问题不是代码问题；
> 已顺手把 CLI 从"直接抛栈"修成"降级话术"（决策/总结/失败处置/总结四处统一兜底）。
> LLM 路径的功能正确性证据来自修复前的 QA 实测（5 条读 + 1 条写确认 + 200 题评测）。

---

## 1. 审查组织与交付物

| 报告 | 领域 | 核心发现 |
|---|---|---|
| [01-contract-orchestrator.md](results/audit/20261121/01-contract-orchestrator.md) | 插件契约 / 调度层 | 契约 v1 只定义 2 个插件（实际 4 个）；CLI 3/4 违约；tools 预算被第 4 个插件打爆且 description 全空；编排层直接 import 插件源码 |
| [02-platform-backend.md](results/audit/20261121/02-platform-backend.md) | 平台后端 / 安全 / 并发 | KB 写越权 + 闸门被 REST 旁路；缓存跨库串数据；演示登录可被 DNS rebinding/反代劫持；审计 332 行操作人全空 |
| [03-nl2s-semantics.md](results/audit/20261121/03-nl2s-semantics.md) | NL2S 语义层 / 可迁移性 | 语义配置已真配置化；但时间表达漏网、冲突过滤静默 0、1 字实体绕过、截断无标记、口径双源（15 类静默错误） |
| [04-capability-modules.md](results/audit/20261121/04-capability-modules.md) | DML/E2S/KB/网关/库存 | 网关伪造 Cookie 即放行；e2s dry_run 仍写库；dml 浮点 ID 静默截断；product_sell 可写负库存；stock 事件接口无鉴权 |
| [05-qa-verification.md](results/audit/20261121/05-qa-verification.md) | QA 黑盒验收 | 100 例 / 94 通过 / 6 缺陷（B5c、B7、D5、D7、D8、F02b），已全部修复复测 |
| [06-hygiene-frontend.md](results/audit/20261121/06-hygiene-frontend.md) | 前端 / 文档 / 仓库卫生 | 125 个测试残留目录（4.6MB）；READM 数字失真；两套前端；8 版 prompt；双路线维护成本 |

QA 证据与原始响应：`results/audit/20261121/qa-artifacts/`；
修复后全量回归报告：`results/test_report_20261121_final.json`。

---

## 2. 本轮已实施修复（按域）

### 2.1 契约 / 调度（原 P0×4 + P1×6）

- `pluginlib/cli.py`：参数读取全兜底，错误调用统一 `BAD_PARAMS` 信封 + 退出码 2，不再 traceback/exit 1。
- `orchestrator/router.py`：tools 预算按插件数缩放（300 + 60×(n-2)，4 插件 420）；新增 `desc_only` 档（412 token，description 非空），模型不再只靠名字猜插件。
- `orchestrator/main.py`：`known_dbs()` 改纯文件扫描，不再 import `plugins.nl2s`；`--check` 与轨迹暴露 manifest 告警；**模型不可用时 4 条路径统一降级话术，CLI 不再抛栈**。
- `orchestrator/route.py`：问句里的库名不再污染 nl2s 的 question（修 D5 同源缺陷，可 0 LLM 命中指标）。
- `plugins/{e2s,kb,dml}/manifest.json`：瘦身到契约上限（≤60/≤40/≤40），kb 补 `returns/examples/top_k.max`。
- `pluginlib/envelope.py` + `contract/plugin_protocol.md`：错误码登记补齐；契约升级 v2（4 插件、object 参数、分发层 6 条隐式约定、预算口径）。
- 新增 `orchestrator/tests/test_contract_conformance.py`（7 条：CLI/预算/长度/分层）。

### 2.2 平台后端（原 P0×3 + P1×6 + QA 6 条）

- KB 写能力收口：`promote` 仅 boss/ops；删沉淀校验 owner/scope；`/api/kb/patterns`、`/api/kb/harvest` 按角色过滤。
- 缓存按库隔离：显式选库（选择器或问句）在缓存路径硬过滤（`_try_cache(db_hint=...)`）。
- 演示登录加固：Host 白名单 + 反代头拒绝 + `Sec-Fetch-Site` + Origin 校验；`/quick` 同规则。
- CSRF 收紧：`Origin: null`/空 netloc/同主机异端口一律拒绝；带 body 的请求强制 `application/json`。
- 审计可归因：`audit` 表 `user_id/dept/role/error_code` 全链路写入（14 处调用点）；非 boss 只能看自己会话的审计。
- 会话安全：改密撤销该账号全部会话；登录锁定 key 改为「账号+来源 IP」，不能远程锁死他人账号。
- QA 缺陷：不存在的 session → 404（不再产生孤儿消息）；超长消息 → 400（`PLATFORM_MAX_TEXT_CHARS=4000`）；删除不存在会话 → 404；analyst「加个备注」确定性拒绝；显式选库不再弹跨库歧义；前端刷新后恢复待确认卡片；`esc()` 补单引号转义。
- 新增 `tests/team/test_platform_p0_fixes.py`（14 条回归）。

### 2.3 NL2S 指标层（原 P0×5 + P1×7）

- 时间表达：`最近N天/周/月/年`、`YYYY年`、`YYYY-MM`、中文年月、锚点年裸月份；解析不了的（上季度/过去半年/具体日期等）**skip 回退**，不再全时段冒充区间。
- 冲突过滤：同维度多值合并 `IN`；与指标自身 filter/status 组冲突时 **skip**，不再静默 0。
- 1 字/未解释实体：严格守卫（"高优先级的工单量"不再无过滤返全库）。
- 截断透明：`data.truncated/row_limit/notice` + 回答末尾提示（含平台指标快路径）。
- `semantics_lint` 硬化 6 类坏配置；`columns` 跨表假列可发现；`_fail` 不再改写未登记错误码。
- 新增 `plugins/nl2s/tests/test_metric_safety.py`（94 条确定性回归）。
- 修复后实测：`最近3个月`→`2026-04-01~2026-07-01`；`北京和上海的销售额`→`IN ('北京','上海')` 且数值与独立黄金 SQL 一致；`cancelled 的销售额`→skip。

### 2.4 能力层 / 外围（原 P0×6 + P1×11）

- 网关鉴权：Cookie 精确解析 + `get_web_session` 真实验证；`/api/v1/stock/*` 只认 `X-API-Key`，伪造 Cookie 401。
- e2s：`ctx.dry_run=True` 等价 `mode=inspect`，**不写库**（新增 e2s 安全套件 4 条）。
- dml：拒绝浮点 ID/布尔 ID（不再 3001.9→3001）；`DML_ALLOWED_DBS` 白名单（默认兼容）；`product_sell` 改库内 `stock_qty >= :sell_qty` 防超卖；engine 用 `finally dispose`。
- stock-flow：价格字段错类型返回 400（不再 503 被重投）；kb 三处 `KBStore` finally close。
- 新增/扩充回归：`test_gateway_contract` 12 条、`test_stock_flow_api` 5 条、`test_dml` 23 条。

### 2.5 文档 / 仓库卫生

- 清理测试残留：**125 个目录 / 4.58MB**（全部仅含 sqlite，逐一校验后删除；修复后跑全量不再再生）。
- README 测试章节改为"以 `run_all_tests.py` 输出为准"，删除过时数字；`platform_app/README` 已知边界同步（闸门已落库等）。
- 修正 `plugins/e2s/README`（dry_run 语义）、`stock-flow/README`（min_stock→sell_qty）、`orchestrator/README`（4 插件/预算）。
- `frontend-redesign/README.md` 标注"设计稿，不参与运行"。
- 新增 **`docs/扩展新功能模块.md`**：新增插件/指标/业务库/写模板/API 的步骤、必须同步修改的文件、8 个耦合热点与测试验收流程。

---

## 3. 冗余 / 耦合 / 变更能力评估（本次验收的核心问题）

### 3.1 功能冗余（同一职责多份实现）

| 冗余 | 现状 | 处置 |
|---|---|---|
| CLI 外壳 | `pluginlib/cli.py` + e2s 自写 + nl2s compat + dml/kb 各一 = 3 套外壳 | 本轮修好 pluginlib；建议 e2s 外壳最终并入（未做，风险低收益低） |
| 返回信封 | pluginlib + e2s/nl2s/kb 各自 `_ok/_fail` = 4 份 | 本轮要求未登记码保留原值；建议统一下沉 pluginlib（P1） |
| 参数校验 | `pluginlib.validate` vs `router._coerce_params` vs dml executor | dml 侧已收紧；router 与 pluginlib 口径仍有两套（P1） |
| 检索栈 | kb retriever / nl2s faq / nl2s selector：分词 3 份、Ollama 2 份、余弦 2 份 | 未合并（跨插件共享需先定共享库边界，P1） |
| 事件/日志表 | messages + turn_trace + usage_log + audit + cache_event/harvest 5 张表重叠 | 未合并；看板口径已注明（P1） |
| 前端 | `platform_app/index.html`（线上）与 `frontend-redesign/index.html`（设计稿） | 已标注后者不参与运行；建议归档 |
| 双路线 | `ChatBI-Dify/` 与主线不共享代码，口径要修两遍 | 建议只留作实验台；口径唯一源=`data/semantics` |
| 版本文件 | excel2mysql 根目录 8 份 prompt_*.txt；mysql-seed 与 ChatBI seed 94.8% 重复 | 建议归档/删除（未做，不阻塞） |

### 3.2 强耦合（改动牵连面）

1. **编排层写了业务规则**：`orchestrator/route.py` 有订单实体词、状态枚举、会员等级、dml 模板名与正则；
   与 `orchestrator/README` 宣称的"不含业务规则"不符。→ 新业务不要继续加规则，拆 `data/business/<db>.json`（P1）。
2. **按插件名/返回字段写死**：`main.py`（库回退/分析）、`render.py`（直渲染只认 nl2s）、`agent_loop.py`（observation 只认 rows）、`router.py`（summary 剥离字段）——第 4 个插件（kb）在工具循环里模型**看不到检索内容**（P1）。
3. **平台直接 import 插件内部**：`server.py` 9 处 `from plugins.nl2s/kb import ...`；新增插件要改平台代码。
4. **e2s ↔ excel2mysql 私有 API**：9 个私有符号；核心库改名一次导入全挂（无降级）（P1）。
5. **共享表所有权不清**：`03_dim_product` 同时是 e2s 导入目标、stock-flow 状态机主表、dml 写目标；一次 e2s 重导入会 DROP 掉库存状态（**未修，P0 级设计风险**，需 e2s 保护表清单/显式 overwrite）。
6. **业务口径双源**：`data/semantics`（指标路径）与 `prompt_builder`/FAQ/docs（LLM 路径）各写一份；只改语义层时 LLM 路径口径不同（P1）。

### 3.3 变更能力（新增/替换要改多少）

| 变更 | 实测改动面 | 结论 |
|---|---|---|
| 新增第 5 个插件 | manifest+plugin+cli + `rbac.ROLE_PLUGINS` + `gate.WRITE_PLUGINS`(写) + 平台渲染分支/快路径 + 测试；调度层 3 处投影未适配 | **非零改动**，约 6~8 文件 |
| 替换 nl2s 实现 | ≥8 文件 / 30+ 处（main/render/router/agent_loop/route/server/rbac/gate/tests） | 不成立"零改动" |
| 换 harness | 插件侧成立（插件不 import orchestrator）；但新 harness 要复刻 `dispatch.py` 6 条隐式约定（已写入契约 v2 §10） | 契约已补齐说明 |
| 新增业务库 | 只改 `data/semantics/<db>.json` + 授权，**代码 0 行**（demo_aftersale 实测） | ✅ 成立 |
| 新增指标/维度 | 只改 `data/semantics/<db>.json` | ✅ 成立 |
| 新增写模板 | tasks.json + lint + manifest options + rbac.ROLE_TASKS（4 处） | 基本成立 |
| 换业务（订单→其他域） | tasks.json 全部模板 + alias + manifest + rbac + route 正则 + server 意图词 + README（7 处） | 不成立，见扩展指南 §6 |

---

## 4. 未修 / 遗留风险（按优先级，均不阻塞当前演示）

| # | 级别 | 问题 | 建议 |
|---|---|---|---|
| R1 | **P0（设计）** | e2s 重导入会 DROP `03_dim_product`，破坏 stock-flow 库存状态 | e2s 增 `E2S_PROTECTED_TABLES`（默认保护 stock-flow 表），需 `overwrite=true` 才重建；stock-flow 用迁移脚本拥有 schema（UNIQUE(product_id)/KEY(status)） |
| R2 | P1 | 工具循环里 kb 结果不可见、`_shrink` 不裁剪 `hits`（40 条原样进 prompt） | manifest 声明 `returns.fields/data_view`，observation/_shrink 按声明投影 |
| R3 | P1 | 平台/编排/插件的参数校验两套口径；`pluginlib.validate` 不递归校验 object | 统一到 pluginlib（coerce 模式），删 router 类型分支 |
| R4 | P1 | e2s 依赖 excel2mysql 9 个私有 API 且 payload 构造无兜底 | 核心库导出稳定公共 API，e2s 包 try 降级为纯规则推断 |
| R5 | P1 | 单机单进程：`CLARIFY`/登录限速/熔断状态进程内；SQLite 单写者 | 多实例前迁 PostgreSQL + Redis（缓存/限速/熔断） |
| R6 | P1 | 网关线程先建后限流、chunked body 不支持；stock-flow 事件接口自身无鉴权 | 前置 Nginx；stock 只暴露网关；receiver 加 API Key/HMAC |
| R7 | P1 | 部分既有测试写真实库（dml `_dml_test`、stock 商品/台账） | 引入 `TEST_MYSQL_DB` 独立测试库 |
| R8 | P1 | 双路线 + 双前端 + 8 版 prompt 未归档 | 归档到 `archive/`，主线只留一套 |
| R9 | P2 | `server.py` 2000 行单文件（HTTP+业务+SQL 执行）；前端 48KB 单文件 | 按域拆 handler/service；前端至少拆 api/render/state 三块 |
| R10 | P2 | 根目录/工作区无 git（架构 md、html 图无版本史）；excel2mysql `llm_breaker.py` 未入库 | 根目录建 git 基线；excel2mysql 提交 `llm_breaker.py`（当前 `git status` 仍 `??`） |

---

## 5. 验收复现命令

```powershell
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
cd E:\dify实战\agent-plugins

# 1) 全量回归（不调 LLM；38 套件，约 60s）
& $PY run_all_tests.py --db --json results/test_report_20261121_final.json

# 2) 契约与预算
& $PY -m orchestrator.main --check

# 3) 本轮新增的 4 个回归套件
& $PY -m orchestrator.tests.test_contract_conformance
& $PY -m tests.team.test_platform_p0_fixes
& $PY -m plugins.nl2s.tests.test_metric_safety
& $PY -m plugins.e2s.tests.test_e2s_safety

# 4) 平台实测（另开一个终端）
& $PY -m platform_app.server     # 浏览器打开 http://127.0.0.1:8800
```

**修复后实测记录**：38/38 套件通过；QA 100 例中 6 个缺陷全部复测通过；
指标路径 CLI 0 LLM 实测 `16 行`（`excel_import 库里每个城市的订单数`）；
LLM 路径因账户余额不足（HTTP 402）返回降级话术而非崩溃（已修）。

**修复后线上冒烟（真实 server + 真实 MySQL，platform.db 备份后恢复）**：

```
PASS health                ['dml','e2s','kb','nl2s']
PASS demo_login            boss
PASS create_session
PASS chat_metric_0llm      path=metric rows=16  head=共 **16** 行。
PASS cross_db_clarify_avoided  clarify=None db=demo_aftersale
PASS bogus_session_404     404 会话不存在，请先新建会话
```

> 说明：LLM 路径本次无法做真实端到端（供应商账户余额不足，HTTP 402），
> 但已实测**失败形态可控**：CLI 与平台均输出降级话术，不抛栈、不 500。

---

## 7. LLM 供应商切换（2026-11-21 验收后追加）

真实 LLM 已从 SiliconFlow 切到 **DeepSeek 官方 API**：

| 项 | 值 |
|---|---|
| Base URL | `https://api.deepseek.com/v1` |
| 模型 | `deepseek-flash`（= DeepSeek V4.1 Flash） |
| 配置位置 | `excel2mysql/.env` 的 `LLM_API_KEY/LLM_API_BASE/LLM_MODEL`；`excel2mysql/环境变量.txt` 同步（注意它优先级更高） |
| 代码兜底默认值 | `orchestrator/llm.py`、`plugins/nl2s/db.py`、`excel2mysql.py` 已同步为 DeepSeek，换机器缺 `.env` 时也不会回落到旧供应商 |
| 切换方式 | 只改上述 3 个变量；系统环境变量优先级最高（可临时覆盖） |

切换后实测（真实调用，非 mock）：

```
契约验收 4 项                全部通过
端到端 12 题                执行成功 12/12   口径 12/12
自由 NL2SQL 执行准确率 22 题  正确率 86.4%（19/22，门槛 0.85）
指标快路径                   0 LLM，16 行
平台全链路（订单状态）        hop1 决策 1.3s / 总 4.2s，回答 completed
```

注意事项：
- API Key 只放 `.env`（已 gitignore），不要提交；本文档不记录明文 Key。
- 若 Key 出现在聊天/日志中，建议到 DeepSeek 控制台轮换一次。
- `deepseek-flash` 默认带推理内容（`reasoning_content`），项目只取 `content`，不影响回答；`LLM_ENABLE_THINKING=0` 保持不变。



- [ ] `PLATFORM_DEMO_LOGIN=0`（默认值仍是演示友好，公网/反代环境必须关）
- [ ] 配置强 `PLATFORM_DEFAULT_PASSWORD`，并 `python -m platform_app.server --reset-passwords`
- [ ] `NL2S_DB_USER` 使用只读账号（仅 SELECT 业务库）；不要回退 root
- [ ] `DML_ALLOWED_DBS` 配置为真实业务库白名单；`E2S_ALLOWED_ROOTS` 限制导入目录
- [ ] HTTPS + 反向代理；Cookie `Secure`（`PLATFORM_COOKIE_SECURE=1`）
- [ ] 备份 `data/platform/platform.db`；确认磁盘/日志目录可写
- [ ] 不要同时运行多个平台实例（SQLite 单写者 + 进程内状态）
- [ ] 按 `docs/扩展新功能模块.md` §7 跑一遍验收命令后再交付

---

*本报告由验收经理（lead）基于 6 份领域报告、QA 证据与修复后回归整理；所有数字来自命令实测。*
