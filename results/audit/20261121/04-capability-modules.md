# 能力层模块审查：DML / E2S / KB / 统一网关 / 库存事件流

- 审查人：能力层模块审查（capability-audit）
- 审查时间：2026-11-21（Asia/Shanghai）
- 工程根：`E:\dify实战\agent-plugins`
- 方式：**只读源码 + 定向实测**。未修改任何源码/配置/数据；实测仅使用 `dry_run`、monkeypatch（进程内替换函数，不落盘）与临时 SQLite（`%TEMP%`，结束后删除）。
- 基线复跑（本审查自测，均为当前代码）：
  - `python -m plugins.dml.tests.test_dml` → `Ran 17 tests ... OK`
  - `python -m plugins.kb.tests.selftest_kb` → `用例 23 条，失败 0 条`
  - `python -m unittest tests.team.test_gateway_contract` → `Ran 6 tests ... OK`
  - `python -m unittest tests.team.test_stock_flow_api` → `Ran 4 tests ... OK`

---

## 1. 职责越界 / 重复实现

### 1.1 e2s 与 excel2mysql：未复制清洗/建表，但复制了「文件发现 + schema 采集 + 说明词典」

**结论：清洗与建表主链路是复用，不是复制**。e2s 直接调用 core：

- 解析：`core.read_excel_robust` — `plugins/e2s/plugin.py:243`
- 类型推断：`core.profile_column` / `core.needs_llm_assist` — `plugins/e2s/plugin.py:511,517,521`
- 建库/建表/灌数：`core.ensure_database` / `core.drop_and_create` / `core.coerce_for_mysql` / `core.insert_data` — `plugins/e2s/plugin.py:408,420,421,422`
- 关系检测：`core.detect_relations` — `plugins/e2s/catalog.py:244`

但存在 4 处实质重复/越界：

1. **文件发现与路径边界重复实现**。excel2mysql 已有 `resolve_files`（`excel2mysql/excel2mysql.py:3446`），e2s 未复用，另写 `resolve_inputs`（`plugins/e2s/plugin.py:111-232`，含 `_within_roots`/上限/拒绝清单）。代价：两套路径语义（e2s 递归、有总大小上限、有 rejected；kb 又一套，见 1.3），边界修复要改多处。
2. **schema 采集与取值裁剪双份实现**。`plugins/e2s/catalog.py:11-16` 明确写「不用 core.collect_schema」并重写：`_table_names/_row_counts/_column_defs/_col_values/_count_distinct`（`catalog.py:72-205`）对应 `excel2mysql.py:3168 collect_schema` + `:2927 build_schema_prompt`。更严重的是**口径已经漂移**：`catalog.py:29-31` 注释称「和 core.build_schema_prompt 同一口径：单值 ≤24 字符」，而 core 里是 `EACH_CAP = 16`（`excel2mysql.py:3067`）。=> 同一数据库会产出两套不一样的 schema 文本（`data/catalog/*` 与 `data/schema_full.txt`）。
3. **中文说明词典双份**。`catalog.TOKEN_ZH`（`catalog.py:49-60`）+ 规则兜底（`catalog.py:417-430`，兜底调用 `core.guess_column_comment`）与 core 的 `COLUMN_COMMENTS`（`excel2mysql.py:2509-2515`）并存，同一字段可能得到两种中文说明。
4. **职责边界声明与代码不符**。`plugins/e2s/plugin.py:6-8` 与契约 §6（`contract/plugin_protocol.md:126-138`）声称 e2s「不执行 SELECT」，但 catalog 直接发 SQL：`information_schema.COLUMNS`（`catalog.py:92-108`）、`SELECT DISTINCT`（`catalog.py:130-158`）、`SELECT COUNT(DISTINCT ...)`（`catalog.py:161-167`）、行数 `COUNT(*)`（`catalog.py:72-90`）。e2s 现在是**一个只读元数据查询 + 建表写库的混合能力**，契约描述需要更新，否则「谁能读库」的权限审查会漏掉它。

### 1.2 dml 是否复制「执行/权限/审计」：执行只做了一半，审计与平台重复

- **执行语义重复**：dml 自己实现 `dry_run` 预演（`plugins/dml/executor.py:148-167`，COUNT 预演）与平台预演（`platform_app/server.py:100-132`，dml 走 `probe["dry_run"]=True` 转插件预演、e2s 走 `mode=inspect`）。两处都定义「确认前看到影响」，且平台注释自认 e2s 的 dispatch dry_run 会短路拿不到信息（`server.py:103-106`）→ 两套 dry_run 语义长期并存。
- **审计重复**：dml 自己 `CREATE TABLE IF NOT EXISTS _dml_audit` 并写审计（`plugins/dml/executor.py:177-185, 222, 286-292`），平台另有 `audit` 表与 `STORE.add_audit`（`platform_app/store.py:25, 615`；写操作审计在 `platform_app/server.py:1126-1129`）。`_dml_audit` **没有任何代码读取方**（全仓 grep 仅 docs/测试引用，见第 5 节）→ 一份只写不读、与平台审计语义重叠的第二审计源。
- **权限**：dml 无角色概念，权限只在平台 `rbac.can_run_task`（`platform_app/rbac.py:66-71`）+ Gate 闸门（`platform_app/gate.py:59-71`），dml 侧只做参数/SQL 模板校验——这一点**没有越界**，是正确的分层；但 dml 也没有任何「业务库允许清单」，见 3.4。

### 1.3 kb 与 nl2s/faq 是否重复检索：是，检索栈共 3 份实现 + 2 份向量客户端

契约刻意要求「插件间不反向 import」（`contract/plugin_protocol.md:3,138`），但代价是同一算法被抄三遍：

| 能力 | 实现点 | 重复情况 |
|---|---|---|
| 中文 1/2-gram 分词 | `plugins/kb/kbcore/retriever.py:25-38`、`plugins/nl2s/faq.py:53,116-128`、`plugins/nl2s/selector.py:19,25-36` | **3 份** |
| 本地 Ollama 向量化 | `plugins/kb/kbcore/embedder.py:76-85`、`plugins/nl2s/faq.py:236-261` | **2 份**（且都用 `KB_OLLAMA_BASE/KB_EMBED_MODEL/KB_EMBED_TIMEOUT` 同一套配置） |
| 混合打分（向量+关键词） | `kb/kbcore/retriever.py:83-147`（0.7 向量 + 0.3 关键词 + 内容 bigram 门槛）、`nl2s/faq.py:330-389`（FAQ 精确→RAG 余弦 0.55→关键词兜底 0.5） | 结构同构、参数各写一套 |
| 余弦实现 | `retriever.py:66-72`（numpy）、`faq.py:264-275`（纯 Python） | 2 份 |

**另一处更需注意的「同名不同义」**：平台层也有一套叫 `kb` 的能力，但它是**问题模式缓存/沉淀**，不是文档知识库：

- 平台 `GET /api/kb/lookup` 调 `CACHE.lookup`（`platform_app/server.py:1509-1515`），`CACHE` 是 `qcache.QueryCache`（`server.py:50`），文档语义见 `platform_app/KNOWLEDGE_CACHE.md:1`「知识库缓存：记录、沉淀、追踪检索」。
- 网关 SDK 的 `kb_lookup()` 打的是上述模式缓存（`api-gateway/sdk/client.py:114-115`），**不是** `plugins/kb` 的文档检索。
- 平台又在入口自建文档 KB 预路由 `_try_kb_direct`（`platform_app/server.py:175 KB_MARKERS、182-222`，直接 `from plugins.kb import plugin as kbplugin` + `kbplugin.run(...)`，`server.py:194-196`），绕开 orchestrator 路由与 `dispatch`。
- orchestrator 的确定性路由 `pick_plugin` **完全没有 kb 规则**（`orchestrator/route.py:169-209` 只有 e2s/dml/nl2s）→ 文档 KB 只能靠「平台硬编码预路由」或「LLM 自由决策」进入，两条入口互不一致。

### 1.4 api-gateway 与 platform_app：编排未重复（做得好），但鉴权/会话签发重复且写平台库

- 网关只做反向代理 + 统一信封 + CORS + 限流 + 错误码映射，**没有复制业务编排**（`api-gateway/gateway.py:191-314`），这是正确边界。
- **但鉴权重复**：网关 import 平台内部 `platform_app.store.Store`，直接对平台 SQLite 建会话并注入 `agent_sid`（`gateway.py:40-48` 定位 DB、`93-105` 单例 Store、`179-180` `create_web_session`）。平台的会话权威在 `platform_app/auth.py:162-181` + `store.create_web_session`（`store.py:849`）。网关属于**跨层写平台库**；同时它对 Cookie 路径不做任何校验（`gateway.py:184-188`），见 3.1。
- **trace 未贯通**：网关生成 `trace_id` 并加 `X-Trace-Id` 转发（`gateway.py:236,364`），但平台从不读取该头，自己另生成 `tr_xxx`（`platform_app/server.py:1607,1623`；`platform_app/transcript.py:120`）；插件 `meta` 里没有 trace 字段（`orchestrator/dispatch.py:216-222,296-302`）。=> 一次请求存在 2~3 个互不关联的 id。
- **平台层有第二条编排路径**：`_try_kb_direct`（文档 KB）与 `_try_cache`（`server.py:246` 起）、指标快路径（`server.py:355-465`）都在平台内联实现，与 `orchestrator` 主链路并列；插件调用同时支持 inproc 与 subprocess（`orchestrator/dispatch.py:225-302`，平台 `PLATFORM_INPROC=1`，`server.py:66`）——同一插件存在两种调用/超时/隔离语义。

---

## 2. 业务耦合：换一个业务要改哪些文件

### 2.1 dml：模板/别名/参数/示例全部硬绑订单域

| 耦合点 | 位置 | 换业务必须改 |
|---|---|---|
| 8 个模板 SQL 里的库表/列 | `plugins/dml/registries/tasks.json:15,34,47,61,73,86,100,115`（`04_fact_order`/`08_fact_refund`/`02_dim_customer`/`03_dim_product` 及状态枚举值） | 全部模板重写 |
| 中文任务别名 | `plugins/dml/alias.py:12-25`（发货/退款/改金额/备注/改等级） | 重写词表 |
| 参数别名（含通用 `id→order_id`、`当前状态→expect_status`、`金额→delta_amount`） | `plugins/dml/alias.py:28-41` | 重写；通用别名会污染新模板（实测：`product_receive` 传 `id` 被丢弃，见 3.4 G3） |
| manifest 对 LLM 的暴露 | `plugins/dml/manifest.json:5,15-21,22-28`（when_to_use/options/examples 只有订单 5 模板，实际 8 个） | 同步更新，否则新模板对 LLM 不可见 |
| 等级枚举 | `tasks.json:76`（普通/银卡/金卡/**钻石**） | 与 `orchestrator/route.py:90-92`（含**铂金**、不含钻石）冲突 |
| 平台任务级权限 | `platform_app/rbac.py:20-25`（ops 只允许 order_ship/refund_finish/order_remark_append） | 新增模板必须改这里，否则 ops 永远无权 |
| 规则路由硬编码 | `orchestrator/route.py:212-257`（备注/发货/退款/等级四条正则 + 具体 task 名） | 新增业务要新增规则，否则只能靠 LLM 自由决策 |
| 平台意图统计关键词 | `platform_app/server.py:137-149`（订单/客户/商品/退款…） | 仅统计口径，需同步 |
| 模板示例与测试 | `plugins/dml/tests/test_dml.py:76,82,88,109`；`plugins/dml/README.md:69,73-77` | 同步 |

**典型证据**：`route.py:247-255` 允许「铂金会员」并映射 `to_level="铂金"`，而 `tasks.json:76` 的 enum 没有「铂金」→ 该句话路由到 dml 后必然 `BAD_PARAMS`。两份等级词表没有单一事实源。

### 2.2 stock-flow：对 `excel_import.03_dim_product` 表结构硬依赖，且该表由 e2s 建

- 表名/库名常量：`stock-flow/src/engine.py:32-39`（`03_dim_product`、`product_status_log`、`product_event_log`），`stock-flow/src/db.py:12`（默认库 `excel_import`）。
- 列级硬绑定：`engine.py:145-177`（INSERT 列清单 `product_id,sku_code,product_name,category_id,brand,list_price,sale_price,cost_price,stock_qty,status,created_at`）、`engine.py:180-252`（读/写 `stock_qty`、`status` 及状态值 `producing/on_sale/sold`，`engine.py:16-18`）。
- 日志表列：`engine.py:80-90`（`from_status/to_status/qty_delta/order_no/warehouse/changed_at`），由 `stock-flow/sql/01_schema.sql:14-32,35-48` 定义；商品表还被 `01_schema.sql:55-57` ALTER 出 `status` 三态。
- 序号表：`engine.py:160-164` 用 `product_id_seq`（`sql/01_schema.sql:7-11`）给非自增商品 ID 取号——这是为了绕开 e2s 建表（`_id` 自增、业务 ID 不自增）。
- 监控查询同名耦合：`stock-flow/src/monitor.py:7` 从 engine import 三个表常量，`monitor.py:14-66` 全部写死这些表。
- 启动前置：schema 需手动 `python src/db.py --init`（`db.py:38-61`），receiver 不做缺表自检（`receiver.py:28` 全局 ENGINE），缺表时 `/events` 全 503。

**交换业务需要改**：`engine.py:16-18,32-39,145-252`（事件类型、状态机、SQL、列）、`sql/01_schema.sql` 全文、`db.py:12` 默认库、`monitor.py` 全部查询、`stock-flow/README.md` 状态机表；`platform_app`/`orchestrator` 若要联动还要改 dml 模板与路由。

### 2.3 跨模块业务耦合（最危险的一处）

`03_dim_product` 同时被三方当作自己的资产：

- e2s 把它当**导入目标**，导入时无条件 `DROP TABLE` 重建（`plugins/e2s/plugin.py:420` → `excel2mysql.py:2305-2333`，`DROP TABLE IF EXISTS` 在 `:2331`，建表只给 `_id` 主键在 `:2313-2321`）；
- stock-flow 把它当**状态机主表**（`engine.py:37`）；
- dml 把它当**写模板目标**（`tasks.json:86,100,115`）。

实测当前 `excel_import.03_dim_product` 结构（只读查询）：
```
PRIMARY KEY 只有 `_id`；product_id 无任何索引/唯一约束
列：_id bigint auto_increment, product_id int, sku_code varchar(64), product_name varchar(32), ... status varchar(32)
行数 73 / 不同 product_id 73
product_id_seq = (1, 3054)
```
=> (a) 一次 e2s 重导入就会删掉 stock-flow 的库存状态与依赖索引，事件台账仍留着旧 product_id，出现「台账有事件、商品不存在」；(b) `product_id` 没有唯一约束，而 stock-flow 用 `WHERE product_id=:pid LIMIT 1`（`engine.py:188-189,222-224`）→ 一旦出现重复 product_id（序号表与导入数据并存时可能），会静默选中任意一行；(c) 无 `status` 索引，状态查询/汇总全表扫。

---

## 3. 稳定性 / 安全缺陷（含复现命令与实测输出）

> 说明：以下复现均在进程内完成，涉及 DB 的用例使用 `dry_run` 或 monkeypatch，**没有真实写库/改文件**；临时 SQLite 位于 `%TEMP%` 并已删除。

### 3.1 【P0】网关鉴权可绕过：任意 `agent_sid` Cookie 即放行；stock 后端本身无鉴权

证据：`api-gateway/gateway.py:184-188`
```python
cookie = self.headers.get("Cookie") or ""
if "agent_sid=" in cookie:
    return "ok", None, None      # 只判断子串存在，不校验会话
```
`require_auth` 只在 `anonymous` 时拒绝（`gateway.py:217-219`）；stock 路由本身要求鉴权（`gateway.py:309-311`），但后端 `stock-flow/src/receiver.py` **没有任何鉴权**（`receiver.py:57-124`，无 Cookie/Key 校验）。

实测（内联脚本：假后端 + 真网关 Handler，随机端口）：
```
[A1] 无任何凭证 GET /api/v1/stock/stock        -> 401
[A2] 伪造 Cookie agent_sid=THIS_IS_FORGED      -> 200 {"code":0,...}
[A3] 伪造 Cookie GET /api/v1/platform/api/role -> 200（假后端不回校验；真后端会再拦，但网关已"放行"）
[A4] 合法 API Key                              -> 200
```
文档与实现相互矛盾：`api-gateway/openapi.json:117`「强制要求 X-API-Key」、`openapi.json:11-14` 全局 security 又包含 CookieAuth；`api-gateway/README.md:125`「商品状态事件入库（强制 API Key）」；`sdk/test_e2e.py:77-83` 只测「不带任何凭证」的 401，**没测伪造 Cookie**，`tests/team/test_gateway_contract.py` 也完全没覆盖 stock。

影响：任何人只要发一个 `Cookie: agent_sid=x` 就能经网关调用 `/api/v1/stock/events|replay|stock`，直接改库存状态、重放死信事件；网关对平台接口也确实把伪造 Cookie 当已登录转给后端（安全依赖后端兜底，与「统一鉴权」的设计声明不符）。

修复：Cookie 路径必须验证会话真实性（查 `platform_app.store.get_session` 或转发前调平台 `/api/role`），stock 路由显式 `require_auth == api_key`（禁用 Cookie），补伪造 Cookie 的契约测试。

### 3.2 【P0】e2s 的 `ctx.dry_run=True` 仍然建库、DROP 建表、灌数（只跳过 catalog）

证据：`plugins/e2s/plugin.py:327-328` 读 ctx.dry_run；`plugin.py:405-433` 建库 + `drop_and_create` + `insert_data` 不判断 dry_run；`plugin.py:437-440` 只有 catalog 因 dry_run 跳过。`plugins/e2s/README.md:58` 还把 `dry_run` 写成契约 ctx 字段。

实测（monkeypatch core 的四个写函数为记录器，避免真实写库）：
```
[E5] ctx.dry_run=True 的 e2s import 结果: ok=True
[E5] 被调用的写库函数: [('ensure_database','audit_probe_db'), ('drop_and_create','audit_probe_db','01_dim_agent'),
                        ('insert_data','audit_probe_db','01_dim_agent',4), ('dispose',)]
```
影响：任何按契约传 `dry_run=True` 认为「不写库」的调用方，实际会**删表重建**；平台目前用 `mode=inspect` 避险（`server.py:113-116`），但插件自身契约是危险的。修复：import 路径在 dry_run 时必须完全短路 DB 写（或让 dispatch 短路后禁止 e2s 再暴露 ctx.dry_run）；把 `mode=inspect` 作为唯一预演语义。

### 3.3 【P0】e2s 重导入会 DROP 掉 stock-flow 的商品主表（共享表无所有权/保护）

证据与实测 schema 见 2.3。`excel2mysql.py:2331` `DROP TABLE IF EXISTS` 是 e2s 每次都执行的既有行为（e2s README:184 也承认「重跑是覆盖」），而 stock-flow 的 `product_status_log/product_event_log` 不在 e2s 的导入集里 → 覆盖后数据/索引丢失但台账保留，状态机失去一致基础。

修复：e2s 增加「受保护表清单/import 目标库白名单」（如 `STOCK_FLOW_PROTECTED_TABLES`），对 stock-flow 拥有的表禁止 drop；或改为 `CREATE TABLE IF NOT EXISTS` + 显式 `overwrite=true` 才重建；schema 由 stock-flow 以迁移脚本拥有（补 `UNIQUE(product_id)`、`KEY(status)`）。

### 3.4 【P0】写路径参数校验缺口：浮点 ID 静默截断、库名无业务白名单、嵌套参数不校验

1) 浮点截断：契约层不校验嵌套 `params` 对象（`pluginlib/validate.py:35-70` 对 `type=="object"` 无分支），dml 参数层 `int(v)` 直接截断（`plugins/dml/executor.py:72-77`）。
```
[G1] 契约层：order_id=3001.9 -> 3001.9 err=None（原样放行）
[G2] dml 参数层：order_id=3001.9 -> 3001（BAD_PARAMS 不会出现）；order_id=True -> 1
```
影响：LLM/调用方给 `3001.9` 会写到 `3001` 这一行，属错行写；`True` 变 `1` 同理。
2) 库名只有正则白名单、无业务库允许清单：`executor.py:127-129` 只做 `[A-Za-z0-9_\u4e00-\u9fff]+`；平台 DB 级权限只对 nl2s 生效（`platform_app/server.py:767` 条件里写死 `plugin == "nl2s"`）。
```
[G4] db=excel_import/e2s_demo/demo_aftersale/mysql/e2s_dirty/excel_import_x -> 全部通过
```
影响：dml 模板表名固定，但可在**任何同名表的库**上执行（`excel_import`、`e2s_demo`、`demo_aftersale` 都有 `04_fact_order` 等），LLM 选错库就会改错业务库；`ROLE_DBS` 收紧时也拦不住 dml/e2s。
3) 通用别名把 `id` 固定映射到 `order_id`（`plugins/dml/alias.py:30`），新业务模板（`product_*`）传 `id` 会被丢弃且失败信封不告知：
```
[G3] product_receive 传 id -> params 缺 product_id，dropped=['id']
```
修复：契约层递归校验嵌套参数并拒绝 float→int/bool→int；dml 与 platform 共用同一参数校验实现；增加 `DML_ALLOWED_DBS`（默认当前业务库）并在插件入口校验；`id` 别名改为按模板 `params` 就近解析而非全局映射。

### 3.5 【P0】超卖：dml `product_sell` 的库存下限由调用方提供，可写负库存

模板：`plugins/dml/registries/tasks.json:100`
```sql
UPDATE ... SET status=:to_status, stock_qty = stock_qty - :sell_qty
 WHERE product_id=:product_id AND status=:expect_status AND stock_qty >= :min_stock
```
`min_stock` 是 required 的外部参数（`tasks.json:106`，desc「库存下限，防止超卖」），没有任何约束保证它 ≥ `sell_qty` 或等于库内真实库存。

实测（真实库只读取样 + dry_run 预演，未写库）：
```
[C] 样本商品 product_id=3053 stock_qty=5 status=on_sale
[C] dry_run min_stock=0 sell_qty=1005  -> would_affect=1
[C] dry_run min_stock=0 sell_qty=999999-> would_affect=1
```
对比 stock-flow 同表规则：库存不足直接 `insufficient_stock` 拒绝（`stock-flow/src/engine.py:235-237`）→ **同一张表、两条写通道不变量不一致**（README:40 声称「共用同一套乐观锁条件」）。

修复：模板改为 `stock_qty - :sell_qty >= 0`（或 `stock_qty >= :sell_qty`）由库内值表达，取消外部 `min_stock`；或把商品写操作统一收归 stock-flow 事件通道，dml 不再直接写 `03_dim_product`。

### 3.6 【P1】stock-flow 事件字段分类错误：坏数值 → 503（可重投），坏整数 → 400

证据：`_produce` 对价格字段直接 `float(...)`（`stock-flow/src/engine.py:170-173`），异常落到通用 `except` → `internal_error`（`engine.py:138-142`），receiver 把 `internal_error` 映射 503（`receiver.py:99-100`）。而 `_int_field` 对整数有校验（`engine.py:262-270`）。

实测（monkeypatch `_record_event` 为 no-op，确保零台账写入）：
```
[B] product_produced list_price='abc' -> error=internal_error  message=could not convert string to float: 'abc'
[B] product_produced qty='abc'        -> error=bad_request
[B] product_sold   product_id='abc'   -> error=bad_request
```
影响：事件源会把「payload 写错」当临时故障无限重投；且对外错误码语义不稳定。修复：数值字段统一 `_num_field` 校验（TypeError→`bad_request`），503 只留给连接/系统错误。

### 3.7 【P1】缺 excel2mysql 依赖时，dml 与 e2s 的失败形态不对称

- dml 在**模块导入期**硬依赖：`plugins/dml/plugin.py:18 import excel2mysql as core`，路径来自 `EXCEL2MYSQL_DIR/E2S_CORE_DIR/../excel2mysql`（`dml/plugin.py:10-12`）。
  实测（把 `EXCEL2MYSQL_DIR` 指向不存在目录后跑 CLI）：
  ```
  [D] python -m plugins.dml.cli describe -> Traceback ... ModuleNotFoundError: No module named 'excel2mysql'
      stdout 无 JSON 信封，exit=1
  ```
  经 `orchestrator.dispatch` 调用时，会被兜底成 `bad_stdout` 的合成 INTERNAL（`orchestrator/dispatch.py:286-293`），用户只看到「插件退出码 X，stdout 没有合法信封」。
- e2s 是懒加载 + 优雅降级：`plugins/e2s/_paths.py:87-112` 抛 ImportError；`plugins/e2s/plugin.py:334-337` 转 `INTERNAL` + 可执行 hint。
  实测：
  ```
  [E3] e2s 缺 core -> ok=False code=INTERNAL
       hint=设置环境变量 E2S_CORE_DIR 指向 excel2mysql.py 目录
  ```
- 且候选路径规则不一致：e2s 只认 `E2S_CORE_DIR` + 同级目录（`e2s/_paths.py:33-39`），dml 还认 `EXCEL2MYSQL_DIR`（`dml/plugin.py:10-12`）。
修复：抽 `pluginlib.corelocator`，统一候选顺序（env → 同级 → 配置），dml 也改成懒加载并返回 `DB_UNAVAILABLE`/`INTERNAL` 信封。

### 3.8 【P1】e2s 依赖 excel2mysql 私有 API，改名/删除时整批导入 INTERNAL（无降级）

引用清单（实测 `hasattr` 确认存在，但都是私名）：`LLM_CONFIG`、`_build_llm_column_payload`、`_call_llm`、`_extract_json`、`apply_database_inference`、`clear_llm_cache`、`llm_infer_database`、`mask_pii`、`needs_llm_assist`。
使用点：`plugins/e2s/plugin.py:551-552`、`plugins/e2s/catalog.py:347,358,367`。
其中 `llm_infer_database` 调用有 try/except（`plugin.py:557-560`），但 **payload 构造的私有调用没有兜底**：

实测（进程内 `del core._build_llm_column_payload`，不改文件）：
```
[E4] 私有 API 缺失 -> 外抛 AttributeError: module 'excel2mysql' has no attribute '_build_llm_column_payload'
     （guarded 会变 INTERNAL，批量导入整体失败）
```
影响：能力层与 excel2mysql 之间是「私有符号」契约，excel2mysql 一次重构就会把 e2s 打挂，且没有「退回规则推断」的兜底。
修复：由 excel2mysql 导出稳定公开 API（如 `build_llm_payload`/`llm_*` 命名空间），e2s 侧把这组调用包进 try 并降级为纯规则推断。

### 3.9 事务/并发/资源（P1/P2 混合）

- **dml 引擎未释放**：`plugins/dml/plugin.py:79` `core.make_engine(db)` 后无 `dispose`（对比 e2s 有 `finally: engine.dispose()`，`e2s/plugin.py:454-458`；catalog 同，`catalog.py:641-646`）→ 每次调用新建连接池，靠 GC 回收。
- **kb 连接泄漏**：`plugins/kb/plugin.py:190,211,238` 每次请求 `KBStore()` 新建 SQLite 连接，插件从不 `close()`（`kbstore.py:133-140` 提供但无调用方）；WAL 文件常驻。
- **kb 忽略 ctx 超时**：`plugin.py:174` 读 `ctx["timeout_s"]` 后只在 ingest 里透传给 `_ingest_one`，而 `_ingest_one` 从未使用该参数（`plugin.py:122-159`）；search 路径也完全不看 `ctx["deadline"]`。平台直调 `_try_kb_direct`（`server.py:193-196`，`{"timeout_s":40}`）→ HTTP 线程可能被 Ollama 拖住（单请求默认 60s，`embedder.py:38-43`），且没有 dispatch 的 BUSY/隔离保护。
- **事务边界（dml）是「业务写 + 审计写」两段提交**（`executor.py:244-250` 业务、`286-292` 审计），审计失败不阻断业务（设计如此，注释 `226-236`），但两段之间崩溃会丢审计；同时 `_ensure_audit` 每个写请求都跑一次 DDL。
- **网关线程模型**：`ThreadingHTTPServer` 先为每个连接起线程，`_SEMAPHORE` 在 handler 内非阻塞获取（`gateway.py:363-375`）→ 慢连接/大并发时线程数不受 `GW_MAX_WORKERS` 保护（stock receiver 用 `process_request` 前置限流更稳，`receiver.py:136-160`）。
- **网关不处理 chunked body**：只读 `Content-Length`（`gateway.py:160-168`），且 `transfer-encoding` 被当逐跳头丢弃（`gateway.py:222-223`）→ chunked 请求转发空 body（后端表现为 JSON 解析失败）。

---

## 4. 能力缺口：作为「可继续扩充的能力层」还缺哪些通用抽象

| 缺口 | 现状证据 | 影响 / 建议 |
|---|---|---|
| **统一 DB 访问层** | 4 套引擎工厂：`excel2mysql.make_engine`（dml `plugin.py:79`、e2s `plugin.py:407`）、`plugins/nl2s/db.py:163-204` `create_engine`、`stock-flow/src/db.py:27-35`；2 份 `.env` 来源（`agent-plugins/.env` vs `excel2mysql/.env`，`stock-flow/src/db.py:9`） | 连接池/超时/只读账号/库白名单无法统一治理；建议 `pluginlib/db.py`：统一配置解析 + pool + 只读/写账号分离 + SQL 超时 |
| **registry 热加载语义不一致** | manifest 每次请求重新扫描（`orchestrator/registry.py:87-131` 无缓存），dml 模板每次调用重载并重跑 lint（`plugins/dml/plugin.py:26-40`），但 inproc 模式下 `importlib.import_module` 缓存模块（`orchestrator/dispatch.py:154`）→ 改 manifest 立即生效、改 plugin.py 需重启 | 需明确的「能力清单版本号 + 插件代码 reload/重启」策略；建议 registry 增加 `(name, version, mtime)` 与健康检查 |
| **统一错误码表** | 4 套：pluginlib 字符串码（`pluginlib/envelope.py:5-23`，18 个，契约表只列 11 个 `contract:96-110`）、网关数字码（`gateway.py:51-65`）、stock-flow 字符串码（`engine.py:EventError`、`receiver.py:97-100`）、平台 `{"ok":false,"error":"..."}`（`server.py` 多处） | 跨层无法按 code 聚合/告警；建议单一 YAML/JSON 错误码表，生成三端常量，网关保留 HTTP→统一码映射 |
| **统一 trace / 日志** | 网关 `trace_id`（hex16）不进入后端（`gateway.py:236` vs `server.py:1607` 自建 `tr_`）；插件 `meta` 无 trace（`dispatch.py:216-222`） | 建议 `ctx["trace_id"]` 由 dispatch 注入并透传到插件 meta / 审计 / 台账；日志统一结构化（plugin, trace, elapsed） |
| **统一结果/导出契约** | 每个插件 `data` 形状自定义（dml `affected`、e2s `tables`、kb `hits`），平台逐个插件手写展示/格式化（`platform_app/server.py:1087-1118` 的 `if plugin == "e2s"/"kb"/else`） | 新增一个能力都要改平台；建议 `returns` 中声明 `schema` 并提供统一导出（CSV/JSONL）适配层，平台按 schema 渲染 |
| **统一文件/路径摄取层** | e2s（`plugin.py:53-232`）与 kb（`plugin.py:60-115`）各写一套允许根/大小/文件数；上限语义不同（e2s 有总量、递归、rejected；kb 无总量、目录非递归、超 MAX_FILES 静默截断） | 建议 `pluginlib/paths.py` 统一策略对象（roots/limits/reject 报告） |
| **统一向量/检索抽象** | tokenize ×3、Ollama ×2（见 1.3） | 建议 `pluginlib/text.py`、`pluginlib/embed.py`（带缓存/超时/冷却），kb 与 faq 共用；或至少共用配置与错误类型 |
| **写操作闸门抽象** | 平台 `Gate` 只覆盖 manifest 插件（`gate.py:44`）；stock-flow 事件写与 kb 导入各走自有路径；dml 自带审计 | 建议「写能力注册」：写入口统一声明 `gate=required/none`、审计字段、幂等键，平台按注册表裁决 |
| **模板/能力元数据单一事实源** | 模板名/参数/等级枚举分散在 `tasks.json`、`alias.py`、`manifest.json`、`route.py`、`rbac.py`、`README.md`（见 2.1） | 建议以 `tasks.json` 为唯一源，构建期生成 manifest options/examples、rbac 默认任务表、README 表、路由提示；lint 增加枚举/词表一致性检查 |
| **DB 结构契约校验** | dml lint 明确不校验表/列存在（`plugins/dml/README.md:159`）；e2s 建表后没有「结构契约」供 dml/stock-flow 校验 | 建议 `catalog` 之外增加机器可读的 `schema.json`（表、列、类型、键），dml lint / stock-flow 启动自检都读它 |
| **统一测试隔离** | `test_dml.py:110,117,133` 连真实 `excel_import` 并 `DROP _dml_audit`；`tests/team/test_stock_flow_api.py:132-135` 直接断言真实商品表；`stock-flow/src/test_flow.py` 写真实商品 | 建议 `TEST_MYSQL_DB` 独立测试库（或事务回滚 + 唯一前缀），CI 不碰业务库 |

---

## 5. 冗余 / 死代码 / 过期资产

| 项 | 位置 | 判定 |
|---|---|---|
| `_dml_audit` 无读取方 | 写：`plugins/dml/executor.py:177-185,286-292`；引用仅 docs/测试（`plugins/dml/README.md:67`、`platform_app/ROLES_AND_DASHBOARD.md:96-100`、`plugins/dml/tests/test_dml.py:117,133,171`） | 只写不读，与平台 `audit` 重复（见 1.2） |
| `_json_default` | `plugins/e2s/plugin.py:585-588` | 定义后无引用（全仓 grep 仅此行） |
| `describe()` | `plugins/e2s/plugin.py:580-582` | 无引用；CLI 直接打印 manifest（`e2s/cli.py:92-93`），dispatch describe 走 CLI（`dispatch.py:305-326`） |
| `forbid_status_from` | `plugins/dml/registries/tasks.json:26` | guard 字段从未被 `executor.py`/`lint.py` 读取 → 声明的保护未生效 |
| `monitor._q` | `stock-flow/src/monitor.py:10-11` | 空函数（原样返回），死代码 |
| dml README 过期 | `plugins/dml/README.md:69`「现有模板（5 个）」（实际 8）；`:118,130`「校验 10 类错误 / 夹带多发语句」（`lint.py:16-73` 只有 8 项，且**没有多语句检查**） | 文档与实现漂移 |
| e2s README 失实 | `plugins/e2s/README.md:49`「mode=import … 不调 LLM」；实际 import 会做 LLM 类型推断（`plugin.py:367-378,520-573`）与 catalog 中文（`catalog.py:335-372`）；`:58` `ctx.dry_run` 语义危险（见 3.2） | 成本/隐私预期错误 |
| e2s manifest 示例不可用 | `plugins/e2s/manifest.json:35,42` 的 `E:/data/...` 不在默认允许根 `data/uploads`（`plugin.py:53-61`） | 照示例执行必 `PATH_NOT_ALLOWED` |
| kb manifest 与代码矛盾 | `plugins/kb/manifest.json:7-13`（只允许 search/ingest/status，且强调「不是 import」）vs `plugins/kb/plugin.py:176-183` 显式把 `import/导入` 归一化为 `ingest` | 契约说明未跟随兼容逻辑 |
| 契约文档漂移 | `contract/plugin_protocol.md:158` 单表 md 标题 `# 03_dim_product（20 行）`，而实现与种子文件都是 `## `（`plugins/e2s/catalog.py:515`、`data/catalog/excel_import/03_dim_product.md:1`）；契约错误码表 `:96-110` 缺 `PATH_NOT_ALLOWED/TEMPLATE_UNSAFE/AFFECTED_MISMATCH/KB_UNAVAILABLE` 等（`pluginlib/envelope.py:5-23`） | 文档不再是契约事实源 |
| 未登记错误码导致 hint 退化 | `plugins/kb/plugin.py:218-220` 对 `KB_UNAVAILABLE` 不传 hint；`pluginlib/envelope.py:41-43` 回退「未登记的错误码」 | 实测：`hint='未登记的错误码（KB_UNAVAILABLE）'`，违反契约 §4「hint 必须可执行」（`contract:93`） |
| 语义复用错误码 | `plugins/kb/plugin.py:247` 用 `NO_SCHEMA_FOUND`（表义「检索不到相关表」，`envelope.py:15`）表示「知识库没有相关内容」 | 客户端无法按码区分表检索/文档检索 |
| 两套库存测试 | `stock-flow/src/test_flow.py`（引擎自测，未进一键套件）vs `tests/team/test_stock_flow_api.py`（契约验收） | 内容重叠；`run_all_tests.py:38-79` 只收录后者 |
| 网关 e2e 未入回归 | `api-gateway/sdk/test_e2e.py` 需三个服务在线，`run_all_tests.py` 未收录；README:135 与 `team/FINAL_ACCEPTANCE.md:27` 以其「20/20」为验收证据 | 该证据不会在回归中复跑，且无伪造 Cookie 用例（见 3.1） |
| 明文密钥 | `api-gateway/config.json:4-7`（4 个 demo API Key 明文）、`sdk/test_e2e.py:18-19` 硬编码 | README:26 自认演示级；生产前必须迁移 |
| 仓库根 125 个测试残留目录 | `agent-plugins/kb_test_*`、`team_kb_*`、`team_cache_*`、`team_platform_*`、`tmptjf2_98x` | 已被 `.gitignore` 忽略，但污染交接工作区；根因：测试进程环境 `TEMP/TMP` 被清除时 `tempfile` 回退 cwd |
| `data/schema_full.txt`/`schema_clean.txt` | 无源码引用（全仓 grep 0 命中） | excel2mysql 旧产物，非当前消费路径 |
| `data/catalog/e2s_dirty` 半套 | 只有 `case1_标题与空格.md` + `_index.json` | 无消费方/无法选表的过期 catalog 目录 |

---

## 6. P0 / P1 / P2 排序

### P0（必须修，安全/数据破坏面）

| # | 缺陷 | 证据 | 影响 | 可执行修复 |
|---|---|---|---|---|
| P0-1 | 网关鉴权绕过（伪造 Cookie 即 200；stock 后端无鉴权） | `gateway.py:184-188,217-219,309-311`；实测 A2；`openapi.json:117`、`README.md:125` 声称强制 Key | 未授权改库存/重放死信/绕过平台鉴权面 | Cookie 路径校验真实会话；stock 仅 API Key；双后端都加验签；补契约测试 |
| P0-2 | e2s `ctx.dry_run=True` 仍建库+DROP+灌数 | `e2s/plugin.py:327-328,405-433,437-440`；实测 E5；`e2s/README.md:58` | 调用方以为预演，实际删表重建 | dry_run 短路全部 DB 写；只保留 mode=inspect 语义 |
| P0-3 | e2s 无条件下 DROP 共享业务表 `03_dim_product`，无保护清单/无 schema 所有权 | `e2s/plugin.py:420` → `excel2mysql.py:2305-2333`；实测 schema 只有 `_id` 主键 | 库存状态/索引丢失，事件台账与商品脱节 | 受保护表清单 + `overwrite` 显式开关；stock-flow 以迁移脚本拥有 schema（补 UNIQUE/索引） |
| P0-4 | 写路径参数/库校验缺口：float→int 截断、嵌套参数不校验、库名无业务白名单 | `executor.py:72-77,127-129`；`pluginlib/validate.py:35-70`；`server.py:767`；实测 G1/G2/G4 | 错行写、写错业务库；DB 级权限收紧也拦不住 dml/e2s | 契约层递归校验并拒绝 float/bool→int；`DML_ALLOWED_DBS` 入口校验；dml/e2s 接入 `can_use_db` |
| P0-5 | 超卖：dml `product_sell` 的 `min_stock` 由调用方给出，可写负库存 | `tasks.json:100-107`；实测 C（stock=5，min_stock=0，sell_qty=1005 → would_affect=1）；对比 `stock-flow/src/engine.py:235-237` | 手工通道与自动通道不变量冲突，库存可负 | 模板改 `stock_qty >= :sell_qty`（库内值判定）；商品写操作优先统一走 stock-flow |
| P0-6 | stock-flow 事件接口无鉴权/无签名，README 声称有「事件签名」校验 | `receiver.py:57-124`、`engine.py:42-61`；`stock-flow/README.md:18`；直连 8801 即可改库存 | 数据污染/伪造事件；与 P0-1 叠加成完整未授权写路径 | 加 API Key/HMAC + 时间戳防重放；对外只暴露网关；修正 README |

### P1（应修，稳定性/一致性/可维护性）

| # | 缺陷 | 证据 | 影响 | 可执行修复 |
|---|---|---|---|---|
| P1-1 | e2s 依赖 excel2mysql 私有 API 且无降级 | `e2s/plugin.py:551-552`、`catalog.py:347,358,367`；实测 E4 AttributeError | excel2mysql 重构即打挂批量导入 | core 导出公开 API；payload 构造包 try 降级规则推断 |
| P1-2 | 缺依赖失败形态不对称（dml 崩溃无信封 vs e2s 优雅 INTERNAL） | `dml/plugin.py:10-12,18`；`e2s/plugin.py:334-337`；实测 D/E3 | 运维/LLM 看到不可执行的 INTERNAL；换机器行为不一致 | 统一 `pluginlib.corelocator` + dml 懒加载 |
| P1-3 | 审计双份：插件 `_dml_audit` 只写不读，平台审计才是可查源 | `executor.py:177-185,286-292` vs `store.py:25,615`、`server.py:1126-1129` | 两套痕迹不一致、排障走错表 | 删除插件侧审计表写，改为把审计字段返回给平台统一落库 |
| P1-4 | 过期/不可发现 registry：8 模板对 LLM 只暴露 5，ops 只允许 3，README 写 5 | `tasks.json:10-123` vs `manifest.json:15-21` vs `rbac.py:20-25` vs `README.md:69`；`stock-flow/README.md:32` 声称 dml 可转待售 | `product_receive/sell/restock` 实际不可被常规调度发现 | 构建期由 tasks.json 生成 manifest options/examples 与 rbac 默认任务表 |
| P1-5 | 口径漂移：catalog 与 core schema prompt 双实现且常量不同（24 vs 16） | `catalog.py:11-16,29-31,72-205` vs `excel2mysql.py:3066-3067,3168` | 同一库两套 schema 文本，nl2s 与外部工具看到的事实不一致 | 抽公共 schema 元数据模块，或从 core 导出稳定 API 供 catalog 使用 |
| P1-6 | stock-flow 坏数值字段 → 503（可重投） | `engine.py:138-142,170-173`、`receiver.py:97-100`；实测 B | 事件源无限重投；错误码语义不稳 | `_num_field` 校验统一 400；503 仅系统错误 |
| P1-7 | kb 未登记错误码 → hint 退化为「未登记的错误码」 | `kb/plugin.py:218-220`、`envelope.py:5-23,41-43`；实测 H2 | 用户拿到不可执行提示；契约 §4 违约 | 登记 `KB_UNAVAILABLE`；错误码表由 contract 生成 |
| P1-8 | 文档 KB 与查询模式缓存同名不同义 + 检索栈三份实现 + 平台预路由绕过 dispatch | `server.py:50,175-222,1502-1515`、`sdk/client.py:114-115`、`route.py:169-209`（无 kb 规则）；tokenize ×3 / Ollama ×2 | 调用方/运维误判能力归属；kb 入口不受 dispatch 超时/隔离保护 | 重命名（docs-kb / query-cache）；平台预路由改 orchestrator 规则；抽 `pluginlib/text|embed` |
| P1-9 | 测试污染真实业务库（DROP 审计表、写真实商品） | `test_dml.py:110,117,133`、`tests/team/test_stock_flow_api.py:132-135`、`stock-flow/src/test_flow.py` | 本地/CI 跑测即改业务数据 | 独立测试库或事务回滚；`TEST_MYSQL_DB` |
| P1-10 | kb 忽略 ctx 超时 + 平台直调，HTTP 线程可被 Ollama 拖住；dml 引擎/kb 连接未释放 | `kb/plugin.py:122-159,174`、`server.py:193-196`、`dml/plugin.py:79`、`plugin.py:190,211,238` | 平台卡顿/连接泄漏 | 插件内检查 deadline；平台走 dispatch；共享 store/engine 单例 |
| P1-11 | 网关直接写 platform DB 签发会话（越界）+ trace 断裂 | `gateway.py:40-48,93-105,179-180,236`；`server.py:1607`；`dispatch.py:216-222` | 会话状态双写、鉴权权威分散；trace 无法跨层排障 | 平台提供签发接口；dispatch 注入 trace_id 到 ctx/meta |

### P2（优化/一致性/卫生）

| # | 项 | 证据 |
|---|---|---|
| P2-1 | 两个校验器关键字不一致（`executor.py:26-27` 缺 `LOAD_FILE`；`lint.py:12-13` 有），且 `FORBIDDEN` 含 `REPLACE` 会误杀合法 `REPLACE()` 模板 | `executor.py:25-27` vs `lint.py:11-13` |
| P2-2 | lint 无「多语句」检查，README 宣称 10 类 | `lint.py:16-73`、`README.md:118,130` |
| P2-3 | dml 模板不校验表/列存在性 | `README.md:159`；实测 schema 变化后 lint 仍通过 |
| P2-4 | e2s manifest 示例路径越界 | `e2s/manifest.json:35,42` vs `plugin.py:53-61` |
| P2-5 | catalog md 标题级别与契约不一致 | `catalog.py:515` vs `contract/plugin_protocol.md:158` |
| P2-6 | e2s README「import 不调 LLM」失实 | `e2s/README.md:49` vs `plugin.py:367-378,520-573` |
| P2-7 | kb manifest 只列 3 mode，实现兼容 import | `kb/manifest.json:7-13` vs `kb/plugin.py:176-183` |
| P2-8 | 网关线程先建后限流；chunked body 丢失 | `gateway.py:160-168,222-223,363-375` |
| P2-9 | API Key 明文配置/测试硬编码 | `api-gateway/config.json:4-7`、`sdk/test_e2e.py:18-19` |
| P2-10 | 网关 e2e、stock 引擎自测未进一键回归 | `api-gateway/sdk/test_e2e.py`、`stock-flow/src/test_flow.py` vs `run_all_tests.py:38-79` |
| P2-11 | 死代码/死配置 | `e2s/plugin.py:580-588`、`tasks.json:26`、`monitor.py:10-11` |
| P2-12 | 错误码语义复用 | `kb/plugin.py:247` vs `envelope.py:15` |
| P2-13 | 仓库根 125 个测试残留目录 | `kb_test_*/team_kb_*/team_cache_*/team_platform_*/tmptjf2_98x`（`.gitignore` 已忽略） |
| P2-14 | 过期产物/半套 catalog | `data/schema_full.txt`、`data/schema_clean.txt`（0 引用）、`data/catalog/e2s_dirty/` |
| P2-15 | 事件类型/品牌/分类词表 toy 化（仅 dev 工具） | `stock-flow/src/simulator.py:14-18,63-95` |

---

## 7. 总体结论

1. **能力层的「主链路复用」做得不错**：dml 的模板化写 + 乐观锁 + 影响行数校验；e2s 复用 excel2mysql 的清洗/建表主链路；kb 的父子分段 + 引用溯源；网关只做代理不复制编排；stock-flow 的幂等 + 事务 + 状态机——四项基线套件全过（17/23/6/4）。
2. **最严重的三个结构问题**都出在「能力层之间没有契约」：
   - 网关把「Cookie 存在」当「已登录」，而 stock 后端无鉴权（P0-1/P0-6）；
   - e2s 把 `03_dim_product` 当自己的导入目标、stock-flow/dml 当自己的业务表，没有任何所有权/保护/结构契约，一次重导入即可破坏状态机（P0-3）；
   - dml 模板把「防超卖」外包给调用方参数，同一张表的两条写通道不变量不同（P0-5）。
3. **阻碍扩充的核心不是缺功能，而是缺抽象**：无统一 DB 访问、错误码、trace、结果契约、路径摄取、向量检索、registry 生命周期；当前每加一个能力，要同步改 `tasks.json + alias.py + manifest.json + route.py + rbac.py + platform/server.py + README`（7 处）。
4. 建议的改造顺序：先补「统一 DB 访问 + 库白名单 + 错误码表」（一次解决 P0-4 与跨层排障），再补「写能力注册 + 受保护表/schema 契约」（P0-3/P0-5/P1-3），最后做「registry 元数据单一事实源 + 检索/路径公共库」（P1-4/P1-8/P1-9）。

> **声明：本次为只读审查，未改动任何源码、配置或数据。** 报告仅为审查产物；实测均为 dry_run / monkeypatch / 临时目录内进程内验证。

---

### 附：本报告关键复现命令（可按需重跑）

```powershell
$env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'
$py = 'E:\dify实战\excel2mysql\.venv\Scripts\python.exe'
cd E:\dify实战\agent-plugins

# 基线（四套）
& $py -m plugins.dml.tests.test_dml
& $py -m plugins.kb.tests.selftest_kb
& $py -m unittest tests.team.test_gateway_contract -v
& $py -m unittest tests.team.test_stock_flow_api -v
```
- 网关伪造 Cookie 复现：见 3.1（内联脚本：假后端 + `gateway.BoundedServer`，请求带 `Cookie: agent_sid=THIS_IS_FORGED` → 200）。
- e2s dry_run 写库复现：见 3.2（monkeypatch `core.ensure_database/drop_and_create/insert_data` 为记录器，`ctx={"dry_run":True}`，观察四函数被调用）。
- dml 浮点截断/别名丢弃/库名放行复现：见 3.4（直接调 `pluginlib.validate.validate_params`、`plugins.dml.executor._validate_params`、`_render`、`plugins.dml.alias.normalize_params`，不连库）。
- 超卖 dry_run 复现：见 3.5（`core.make_engine("excel_import")` + `ex.execute(..., dry_run=True)`，只读）。
- stock-flow 错误分类复现：见 3.6（`engine.apply_event` + monkeypatch `_record_event`，进程内不写台账）。
- e2s 缺依赖/私有 API 复现：见 3.7/3.8（monkeypatch `_paths._core_candidates`、进程内 `del core._build_llm_column_payload`）。
- kb 错误码 hint 复现：见第 5 节（临时 `KB_DB_PATH` + 注入 `EmbedError`）。
