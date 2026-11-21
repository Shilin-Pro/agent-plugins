# 缺陷台账（BUGS）

> 维护：A1 缺陷猎人；状态由 A2/A4 更新。
> 证据原则：每条都要有「复现命令 + 实际输出」；静态推断标注「未实测」。

| ID | 级别 | 模块 | 症状（用户可感知） | 根因 | 状态 |
|---|---|---|---|---|---|
| BUG-001 | P0 | platform_app/server.py | 平台服务无法启动/编译 | 源码被写坏：缓存块中混入 `if not r://n ...` 字面量 | ✅ 已修（热修，A0） |
| BUG-002 | P0 | platform_app/server.py | 制度/文档类提问必 500 | `_try_kb_direct` 把 user_id 字符串传给 `Store.log_usage(user=dict)` | ✅ 已修（见 FIXES.md） |
| BUG-003 | P1 | platform_app/rbac.py + server.py | kb 不在任何角色插件清单；直通路径不校验插件权限 | 新增 kb 插件未注册进 RBAC，直通路径绕过 `can_use_plugin` | ✅ 已修（见 FIXES.md） |
| BUG-004 | P1 | api-gateway/gateway.py | Web 端经网关登录必 401 | 所有 platform 路由 `require_auth=True`，与 README/OpenAPI 的「登录免鉴权」冲突 | ✅ 已修（见 FIXES.md） |
| BUG-005 | P1 | api-gateway/gateway.py | 浏览器 Cookie 模式被 CORS 拦截 | `Access-Control-Allow-Origin: *` 与 `Allow-Credentials: true` 同时出现，浏览器拒绝 | ✅ 已修（见 FIXES.md） |
| BUG-006 | P1 | stock-flow/src/engine.py | 畸形事件返回 503，事件源无限重投 | `validate_envelope` 在 try 之外抛 `EventError`，receiver 只识别返回码 | ✅ 已修（见 FIXES.md） |
| BUG-007 | P2 | stock-flow/src/receiver.py | 重放成功后仍留在死信队列，可反复重放 | 事件台账用 `INSERT IGNORE`，重放成功不更新原失败行 | ✅ 已修（见 FIXES.md） |
| BUG-008 | P2 | platform_app/server.py | kb 导入确认后显示「影响 None 行」 | `do_confirm` 只对 e2s/dml 分支渲染，kb 落入 dml 文案 | ✅ 已修（见 FIXES.md） |
| BUG-009 | P0 | data/platform/platform.db | 四个账号全部无法登录（口令与 .env 失配） | 改 `.env` 后未执行 `--reset-passwords`，哈希仍是旧值 | ✅ 已修（运维动作，A0） |
| BUG-010 | P2 | api-gateway/gateway.py | 每个 API Key 请求新建一条 web_session | 未复用有效会话，SQLite 写放大 | 📝 记录（本轮不修，需会话复用/撤销设计） |

## 证据明细

### BUG-001 源码损坏（P0）
- 复现：`python -m compileall -q platform_app` →
  `SyntaxError: invalid syntax` at `platform_app/server.py:571`，内容为
  `if not r://n            r = _try_kb_direct(...)`。
- 影响：`platform_app` 无法 import，整个平台不可用；原有离线用例不覆盖 import，故曾显示「全绿」。
- 修复：还原为 `if cached is None: r = _try_kb_direct(...); if r: return r`。
- 回归：`tests/team/test_platform_smoke.py::test_health`（先编译/启动，再断言健康）。

### BUG-002 KB 直通崩溃（P0）
- 复现（HTTP）：登录 boss 后 `POST /api/chat {"text":"员工出差住宿标准是多少？"}` →
  `HTTP 500 {"error":"服务内部错误","err_id":"..."}`；服务端 traceback：
  `_try_kb_direct -> STORE.log_usage((user or {}).get("id"), ...)` →
  `AttributeError: 'str' object has no attribute 'get'`。
- 影响：所有命中知识库的文档类提问都 500；且崩溃前已写入 assistant 消息，形成「半条消息」脏数据。
- 期望：返回 200 + 知识库原文/引用，并正确记录 usage（user_id/role）。
- 根因：`Store.log_usage(self, user, ...)` 要 dict，调用方传了 id 字符串。

### BUG-003 知识库 RBAC 缺口（P1）
- 事实：`orchestrator.registry.discover()` 能发现 kb，`/api/health` 也列出 kb；
  但 `rbac.ROLE_PLUGINS` 四个角色都没有 kb，`handle_chat(only_plugins=allowed)` 时 tools 里永远没有 kb。
- 旁路：`_try_kb_direct` 直接调用插件，不检查 `can_use_plugin`；角色权限调整对它无效。
- 期望：kb 作为只读检索能力对四类角色开放（导入仍走 Gate 人工确认）；直通路径也过权限层。

### BUG-004 网关公开登录被拦（P1）
- 复现：`POST http://127.0.0.1:8901/api/v1/platform/api/login`（无 Cookie/Key）→
  `401 {"code":40101,"message":"login required or provide X-API-Key"}`。
- 对照：README「接口清单」标注登录为「免鉴权」；`client.js` 的 Web 用法就是先经网关登录。
- 影响：浏览器无法通过统一网关建立会话，网关的 Cookie 模式名存实亡。

### BUG-005 CORS 通配 + 凭证（P1）
- 复现：`GET /api/v1/platform/api/users` 带 `Origin: http://127.0.0.1:5173` →
  响应头 `Access-Control-Allow-Origin: *` 且 `Access-Control-Allow-Credentials: true`。
- 影响：浏览器对 `credentials: include` 的请求要求 ACAO 为具体源，`*` 会被拒绝；Web SDK 必挂。
- 期望：回显请求 Origin（并在白名单内），同时 `Vary: Origin`。

### BUG-006 畸形事件 503（P1）
- 复现：`POST /events {"event_id":"X","event_type":"product_produced",...}`（缺 event_time 或
  `event_type` 非法）→ `503 {"error":"internal_error"}`（应按契约 400/bad_request）。
- 影响：事件源把「永久性坏报文」当可重投错误，无限重试并污染监控成功率。
- 根因：`apply_event` 的 `validate_envelope` 在 try 之外；receiver 的 `except Exception` 统一 503。

### BUG-007 重放后死信不消失（P2）
- 复现：produce → 未入仓直接 sell（409，进死信）→ receive 转 on_sale → `POST /replay` 成功 →
  `GET /deadletter` 仍包含该 event_id。
- 影响：运营误以为重放失败，反复重放；死信队列永久膨胀。
- 根因：`_record_event` 用 `INSERT IGNORE`，重放成功不会把原 `rejected` 行更新掉。

### BUG-008 kb 确认文案错误（P2）
- 现状：`do_confirm` 只区分 e2s 与「其他」，kb 落入 dml 分支，输出
  `已执行 kb，影响 None 行` 并展示 `task/affected/table` 全 null。
- 期望：显示导入文档数、分块数、跳过数。

### BUG-009 账号口令失配（P0，环境）
- 复现：用 `.env` 的 `PLATFORM_DEFAULT_PASSWORD` 登录 → 401；直接校验哈希全为 False。
- 根因：`Store._seed_users` 对已存在用户 `INSERT OR IGNORE`，改 `.env` 不会更新哈希；
  文档要求的 `--reset-passwords` 未在当前库执行。
- 处理：执行 `python -m platform_app.server --reset-passwords`，4/4 校验通过、HTTP 登录 200。
- 防复发：启动时检测「配置口令能否登录 boss」，不一致则打印明确告警（本轮加）。

### BUG-010 API Key 会话写放大（P2，记录）
- 现状：每个带 X-API-Key 的请求都 `create_web_session()` 插一行。
- 影响：网关流量越大，`web_session` 表膨胀、SQLite 写越多；`expires_at` 清理只能兜底。
- 本轮结论：记录，不修（涉及会话复用/撤销语义，另开设计）。


---

## 修复与复测（2026-11-19 下午）

| ID | 修复文件 | 关键改动 | 回归用例 | 结果 |
|---|---|---|---|---|
| BUG-001 | `platform_app/server.py` | 还原被写坏的 cache→KB 分支 | `tests.team.test_platform_smoke::test_health_and_plugins` | ✅ |
| BUG-002 | `platform_app/server.py` | `log_usage(user, ...)` 传 dict；KB 命中不再 500 | `test_platform_smoke::test_boss_login_then_kb_question` | ✅ |
| BUG-003 | `platform_app/rbac.py`、`server.py` | kb 注册为四类角色只读能力；直通路径校验 `can_use_plugin` | `test_kb_rbac::*` | ✅ |
| BUG-004 | `api-gateway/gateway.py` | `PUBLIC_PATHS`（login/users/logout/health）免鉴权 | `test_gateway_contract::test_login_is_public` 等 | ✅ |
| BUG-005 | `api-gateway/gateway.py` | 带凭证时回显 Origin + `Vary: Origin` | `test_gateway_contract::test_cors_*` | ✅ |
| BUG-006 | `stock-flow/src/engine.py` | 信封/字段类型错误返回结构化 `bad_request`（400） | `test_stock_flow_api::test_missing_required_field_is_400` 等 | ✅ |
| BUG-007 | `stock-flow/src/monitor.py`、`receiver.py` | 重放成功后更新台账，死信消失 | `test_stock_flow_api::test_replay_clears_deadletter` | ✅ |
| BUG-008 | `platform_app/server.py` | kb 导入确认显示文档数/分块数 | `test_kb_confirm` | ✅ |
| BUG-009 | `platform_app/store.py`、`server.py` | 新增 `configured_password_matches()` + 启动告警；当前库已重置 | `test_platform_smoke::test_configured_password_drift_is_detectable` | ✅ |
| BUG-010 | — | 未修；已在报告中列为残余风险 | — | 📝 |

## 已排除的假设（避免误修）

- **「kb 预演会真的写库」**：`_preview_write` 对 kb 传 `dry_run=True`；`orchestrator.dispatch.run`
  在子进程模式对 `dry_run` 直接短路返回，不执行插件，因此不会提前落库。
  直接 `plugins.kb.plugin.run(..., dry_run=True)` 确实会写——因为 `dry_run` 是分发层参数，
  kb 插件本身不认。两者不能混为一谈。结论：平台路径无此缺陷；插件 API 的误用风险记录在案。
- **「网关登录 403 是跨站校验坏了」**：实测 `_cross_site` 只比较 host（忽略端口），
  用 `localhost` 访问 `127.0.0.1` 后端时会被拒；这不是本次登录 401 的原因，
  且同 host 不同 port 被当作同源属于既有设计取舍，未在本轮改动。

## 文档同步

- 角色能力表（`platform_app/README.md`、`ROLES_AND_DASHBOARD.md`）已加 kb 只读检索说明。
- 口令说明已从「demo1234 / 改哈希或删库」改为「env/.env → 随机生成 / `--reset-passwords`」。

## 第二轮：框架升级 + LLM 切换后新发现（2026-11-19 晚）

| ID | 级别 | 模块 | 症状 | 根因 | 状态 |
|---|---|---|---|---|---|
| BUG-011 | P0 | platform_app/server.py | 缓存未命中后所有 LLM 查询/写意图 500 | 缓存 miss 分支 `return cached`（None） | ✅ 已修 |
| BUG-012 | P1 | orchestrator/main.py + server.py | LLM 把库名留空/臆造 `order_db`，插件 BAD_PARAMS 或查错库 | `default_db` 只进规则路由；平台事后改 params 已来不及 | ✅ 已修（执行前 allowed_dbs 回退） |
| BUG-013 | P1 | platform_app/server.py | 多轮会话里第二个数据问题被答成「缺少数据库」 | history 含当前这句，且非追问也传 history，规则路由被禁用 | ✅ 已修 |
| BUG-014 | P1 | plugins/nl2s/empty_repair.py | 1 月订单/低分评价/退货率等合法结果被清空 | `suspicious_total` 只认字符串条件，把时间/数值/GROUP BY 当裸总数 | ✅ 已修 |
| BUG-015 | P0 | platform_app/qcache.py | 「2026年2月」命中「1月」缓存返回错数 | `normalize_syn` 丢掉时间数字 | ✅ 已修 |
| BUG-016 | P1 | plugins/nl2s/faq.py | 分类题被注入无关 FAQ，product 表被挤出 prompt → NO_SQL | 关键词兜底阈值 0.15 过低 | ✅ 已修（0.50） |
| BUG-017 | P1 | prompt_builder.py + guard.py | 模型输出 `db.01_dim_category` / `WITH RECURSIVE` 被 guard 拒 | 库名占位符未替换；CTE 正则不支持 RECURSIVE | ✅ 已修 |
| BUG-018 | P2 | tests/team/* | 语义测试依赖 Ollama RAG，CI 上可能挂住 | 测试未关闭 RAG | ✅ 已修（测试内 `NL2S_FAQ_RAG=0`） |

| BUG-019 | P1 | platform_app/qcache.py + server.py | 「最近什么产品卖的最多」缓存返回测试商品 18 | 坏 SQL（数商品行数、无时间过滤）被沉淀且命中跳过 FAQ/LLM | ✅ 已修 |
| BUG-020 | P1 | data/faq/…/faq_防错.md、plugin.py、router.py | 相对时间用 NOW 返回 0；Top1 结果被摘要说“无法判断” | FAQ 变体未覆盖「最近什么…」；总结 prompt 未识别 Top1 | ✅ 已修 |

| BUG-021 | P1 | plugins/kb/kbcore/retriever.py | KB 未命中仍返回 4 条无关差旅内容 | 关键词层用 1-gram 命中率，泛化字（公司/分）也算相关；无最低分/无内容词证据门槛 | ✅ 已修 |
| BUG-022 | P2 | platform_app/server.py（`_try_kb_direct`） | KB 未命中时回退 LLM，但前置路由语义仍偏“知识库” | 未命中应明确“没有相关规定”，不要拿低分内容凑答案 | ✅ 行为已正确（回退 LLM 并说明未找到） |

## LLM 切换（2026-11-19 晚）
- 模型：`deepseek-ai/DeepSeek-V4.1-Flash`（SiliconFlow 实际模型列表确认的准确 ID）。
- 关键参数：`LLM_ENABLE_THINKING=0`。V4.1 Flash 开启思考时，同一个 2000 字 SQL prompt 会长时间不返回甚至超时；关闭后分类题 1.3~2.8s、12 题评测 17s。
- 已同步：`excel2mysql/.env`、`orchestrator/llm.py` 默认值、`plugins/nl2s/db.py` 回退、`excel2mysql.py` 默认值、主要 README。
- 为了兼容新模型：SQL 系统规则要求分类统计用 `WITH RECURSIVE` 上卷；guard 支持 `RECURSIVE`；prompt 的 `` `db` `` 占位符替换为真实库名。

| BUG-023 | P2 | platform_app/index.html | 前端观感差、操作不便（要手输库名、无搜索/删除会话、alert 弹窗、表格原样露出 Markdown） | 旧单页只用最简样式，缺少现代布局与 Markdown 渲染 | ✅ 已重做 |
| BUG-024 | P2 | platform_app/auth.py + server.py | 每次登录都要去 .env 翻口令、账号也难记 | 只有「账号+口令」一种入口，改口令还要跑 CLI | ✅ 已简化（快捷登录 + 自助改密 + 书签链接） |

## 残余风险

1. **BUG-010**：网关每个 API Key 请求新建 web_session，流量大时 `web_session` 表膨胀；
   需设计「按 uid 复用 + 撤销」再改。
2. **kb 预演信息量**：确认卡片目前对 kb 显示 `dry_run/cmd`，不是文件/分块预览；
   建议给 kb 增加只读 `preview` 模式（本轮未做，避免扩大改动面）。
3. **dml/e2s 预演**：`_preview_write` 固定走子进程，`dry_run` 被分发层短路，
   dml 的「预演影响行数」实际未执行；这是既有行为，未在本轮改变。
4. **模板/口径类问题**（`_ANCHOR`、语义层）已有独立用例覆盖；2026-11-19 晚已跑
   `--all` 27/27（含真实 V4.1 Flash），旧描述已过时。
