# 修复记录（FIXES）

> 角色：A2 修复工程师。原则：最小 diff、不改验收测试、不引新依赖。
> 完整缺陷索引见 `team/BUGS.md`；验收用例见 `tests/team/`。

## 1. 总览

| ID | 文件 | 关键改动 | 风险/备注 |
|---|---|---|---|
| BUG-001 | `platform_app/server.py:571` | 还原被写坏的 cache→KB 分支 | 纯语法修复，无行为扩张 |
| BUG-002 | `platform_app/server.py:180,217` | `_try_kb_direct` 传 `user` dict 给 `log_usage` | 同时保留原有审计/用量记录 |
| BUG-003 | `platform_app/rbac.py:13`、`server.py:186` | kb 注册为四类角色只读能力；直通路径校验 `can_use_plugin` | 导入仍由 Gate 人工确认 |
| BUG-004 | `api-gateway/gateway.py:88,304` | `PUBLIC_PATHS` 白名单：login/users/logout/health | 其它接口仍要求鉴权（有用例） |
| BUG-005 | `api-gateway/gateway.py:142` | 带凭证时回显 Origin + `Vary: Origin` | 白名单外的 Origin 仍不回 ACAO |
| BUG-006 | `stock-flow/src/engine.py:98,262` | 信封/整数字段错误 → `bad_request` | 不改变成功路径 |
| BUG-007 | `stock-flow/src/monitor.py:69`、`receiver.py:119` | 重放成功更新台账为 success | 只更新原 rejected/error 行 |
| BUG-008 | `platform_app/server.py:971` | kb 导入确认显示文档数/分块数 | 仅文案分支 |
| BUG-009 | `platform_app/store.py:447`、`server.py:1510` | 配置口令一致性检测 + 启动告警；当前库已重置 | 告警不阻断启动 |

## 2. 细节

### BUG-002 知识库直通 500
- 根因：`Store.log_usage(self, user, ...)` 需要 dict；传 `user["id"]` 字符串。
- 修法：传整个 `user`（`log_usage` 内部已有 `user = user or {}` 兜底）。
- 验证：`test_platform_smoke::test_boss_login_then_kb_question` 走真实 HTTP +
  临时 SQLite + 临时 KB，断言 200/`kb_direct`/引用/usage 的 user_id+role。

### BUG-003 kb 权限
- 根因：新增 kb 插件未进 `ROLE_PLUGINS`；`_try_kb_direct` 不校验插件权限。
- 修法：四类角色都注册 kb（只读检索），直通路径加 `can_use_plugin` 检查。
- 验证：`test_kb_rbac` 用 `mock.patch.dict` 临时收紧 cs，直通必须返回 None。

### BUG-004/005 网关
- 修法：平台路由按 `PUBLIC_PATHS` 决定 `require_auth`；CORS 在
  `credentials=true` 时回显具体 Origin（通配符只作为配置输入，不作为响应值）。
- 验证：`test_gateway_contract` 6 条：公开登录、公开用户列表、受保护 role 401、
  CORS 端到端、CORS 算法单测、聚合健康。

### BUG-006/007 库存事件
- 修法：`apply_event` 捕获校验异常并返回结构化 400；`qty/category_id` 用
  `_int_field` 校验；`/replay` 成功后 `mark_replayed` 更新台账。
- 验证：`test_stock_flow_api` 4 条（真实 MySQL，唯一 event_id）。

### BUG-009 口令失配
- 现状修复：执行 `python -m platform_app.server --reset-passwords`，4/4 校验通过。
- 防复发：`Store.configured_password_matches()` + 启动时告警。
- 验证：`test_platform_smoke::test_configured_password_drift_is_detectable`。

## 3. 未改动
- 没有修改 `tests/team/` 下的断言来迁就实现；唯一新增是 A3 补的 CORS 算法单测。
- 第二轮改了 `excel2mysql/` 的模型默认值/文档；`ChatBI-Dify/`、数据语义配置与既有模板未动。
- 没有把 `RUN_ALL_TESTS` 的通过标准放宽；新增套件只是注册，不改变判定逻辑。

## 第二轮修复（框架升级 + V4.1 Flash）

| ID | 文件 | 改动 | 回归 |
|---|---|---|---|
| BUG-011 | `platform_app/server.py` | 缓存 miss 不再 return None，继续走 LLM | `test_platform_smoke::test_cache_miss_reaches_llm` |
| BUG-012/018 | `orchestrator/main.py`、`platform_app/server.py` | `allowed_dbs` + `default_db` 在插件执行前回退未知/空库名 | 平台实活：3/4/5 月订单、幻觉 `order_db` 回退 |
| BUG-013 | `platform_app/server.py` | history 去掉当前句；仅追问传 history | `test_history_does_not_disable_tool_routing` |
| BUG-014 | `plugins/nl2s/empty_repair.py` | 时间/数值过滤、GROUP BY 不再误判；补比较词噪音 | 语义 11 条 + 原 45 条 |
| BUG-015 | `platform_app/qcache.py` | 时间值进入特征 + 残片去时间词 | `test_cache_time` 3 条 |
| BUG-016 | `plugins/nl2s/faq.py` | 关键词兜底 0.15→0.50 | `test_faq_irrelevant_keyword_not_injected` |
| BUG-017 | `prompt_builder.py`、`guard.py` | 真实库名替换、CTE RECURSIVE | 语义 guard/prompt 用例 |
| BUG-018 | `tests/team/test_nl2s_semantics.py` | 测试内关闭 FAQ RAG | 测试稳定 0.7s |

参数：`LLM_MODEL=deepseek-ai/DeepSeek-V4.1-Flash`、`LLM_ENABLE_THINKING=0`；`NL2S_FAQ_RAG` 可在需要时开/关。


## 会话记录落地（2026-11-19 晚）

- 新增 `platform_app/transcript.py`：PII 掩码、turn_trace、JSONL 冷存档、Markdown/JSONL 导出、保留期清理。
- 新增 `platform.db.turn_trace`：失败轮次保留 SQL/错误码/纠错次数/模型/历史指纹。
- 新增接口：`GET /api/sessions/<sid>/traces`、`GET /api/sessions/<sid>/export?format=md|jsonl`；
  `DELETE /api/sessions/<sid>` 同步删冷存档。
- 新增测试：`tests/team/test_transcript.py`（6 条）+ 平台冒烟导出用例（10 条）；
  全量 28/28。
- 设计文档：`docs/会话记录设计.md`。

## 缓存质量 / 相对时间 / Top1 总结（2026-11-19 晚）

- **BUG-019 缓存污染**：`cache_eligible()` 在沉淀前拒绝「销量题缺 `05_fact_order_item`」
  「相对时间缺时间过滤」「用 NOW/CURDATE 且没有 MAX(时间列)」；启动时 `audit_ineligible()`
  把历史坏模式标 stale。
- 已失效 `query_pattern #29`（返回「团队验收商品 18」的坏 SQL）与 `#40`（CURDATE 基准）。
- **BUG-020 相对时间**：FAQ「相对时间」变体补 `最近/最近什么/最近哪个`；SQL_SYSTEM 增加
  “以数据时间列 MAX 为基准，不用 NOW/CURDATE”。
- **Top1 总结**：`SUMMARY_SYSTEM` 明确「最多/最高且只有 1 行 → 这一行就是答案，
  不要说无法判断」。
- 回归：`tests/team/test_cache_quality.py` 6 条；全量 **29/29**。

## KB 相关度门槛（2026-11-19 晚）

- 根因：`_kw_score` 用中文 1-gram 命中率，「公司迟到几分钟」与《差旅报销制度》
  只共享“公司/分/一”等泛化字，也能得 0.4 分；检索按 top_k 无条件返回。
- 修法（`plugins/kb/kbcore/retriever.py`）：
  1. `content_bigrams()` 抽中文 2-gram 并剔除泛化词表；
  2. 无内容词重叠时，仅 `vec_s >= KB_VEC_ONLY_MIN(0.72)` 放行；
  3. 总分低于 `KB_MIN_SCORE(0.15)` 丢弃。
- 效果：无关问题 0 命中（插件返回 `NO_SCHEMA_FOUND`），相关问题仍保持 3 条引用。
- 回归：`tests/team/test_kb_relevance.py` 4 条；全量 **30/30**。

## 前端重做 + 登录简化（2026-11-19 晚）

### 前端（`platform_app/index.html`，全量重写）
- 视觉：浅色主题 + CSS 变量、侧栏/主区两栏、卡片与表格统一、圆角与阴影克制；
  对话气泡左右分栏、助手消息白卡、SQL 折叠块、元信息标签（插件/跳数/耗时/缓存）。
- 易用：
  - 库选择器放顶栏（不用手打库名）；会话搜索、点击删除（hover ✕）；
  - Enter 发送 / Shift+Enter 换行，输入框随内容增高，发送中显示打字动画；
  - 空状态给 4 个可点击示例；顶部快捷问题 chips；
  - 用 toast 取代 alert；Markdown 渲染（标题/表格/列表/代码块/加粗）；
  - 写操作确认卡片（影响行数/参数/确认、取消）；顶栏导出 MD/JSONL；
  - 移动端：侧栏抽屉 + ☰ 按钮。
- 自查：`node --check` 通过；`getElementById` 引用 0 缺失；标签配对；headless Edge
  截图与 DOM 校验（登录态、空状态、库下拉、会话列表均正确）。

### 登录简化（`auth.py` / `store.py` / `server.py`）
- `POST /api/login/demo`：本机（loopback）点角色直接登录，无口令；
  默认开启，`PLATFORM_DEMO_LOGIN=0` 关闭，非 loopback 一律 403。
- `GET /quick?role=boss`：书签式快捷登录（302 + Cookie）。
- `POST /api/password`：登录后自助设口令，只要 ≥6 位，不要求大小写/符号；
  传了 `old_password` 才校验旧口令。
- 前端登录页两个页签：快捷进入（4 个角色卡）/ 口令登录；侧栏 🔑 设置口令。
- 回归：`tests/team/test_login_simple.py` 10 条；全量 31/31。
