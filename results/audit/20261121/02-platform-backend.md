# 02 · 平台后端 / 安全 / 并发 审查报告

| 项 | 内容 |
|---|---|
| 任务 | 共享任务 `task-2`（平台后端安全/并发/存储/冗余审查） |
| 审查人 | `platform-backend`（受严格验收经理 `lead` 指派） |
| 时间 | 2026-11-21（Asia/Shanghai） |
| 代码基线 | `E:\dify实战\agent-plugins`，HEAD `f130d2f`（`feat(orch): 工具循环（Agent Loop），默认 3 步`），`git status` 仅 `?? results/audit/` |
| 审查范围 | `platform_app/server.py`(1839 行)、`store.py`(1219)、`auth.py`(241)、`rbac.py`(93)、`gate.py`(231)、`qcache.py`(463)、`context.py`、`transcript.py`、`stats_report.py`、`analysis.py`；`platform_app/*.md`；`platform_app/tests/`、`tests/team/`；`data/platform/platform.db` 结构（只读打开） |
| 审查方式 | **只读源码 + 进程内隔离夹具实测**；未启动 `platform_app.server`、未占用 8800；未调用真实 LLM；真实库全程 `mode=ro` 只读（统计）或 `sqlite backup` 到 `%TEMP%` 副本后操作 |
| 已跑套件 | 按纪律**未重跑** offline 27/27、db 35/35。本审查使用自建夹具（见 §0.2）做安全/并发定向复现，共 3 组夹具 24 项断言 |
| 解释器 | `E:\dify实战\excel2mysql\.venv\Scripts\python.exe`（3.11.7），`PYTHONIOENCODING=utf-8` |
| 密钥纪律 | **未读取/输出 `.env` 任何值**。夹具进程内设临时 `PLATFORM_DEFAULT_PASSWORD=TempOnly-Audit-9f3`（仅进程内，非真实口令），使 `store._seed_users()` 不回读 `.env`、不落 `initial_password.txt` |
| LLM 纪律（如实披露） | 全部 HTTP 夹具把 `platform_app.server.orch` 整体替换为 mock（最终复跑实测 `orch.handle` 调用次数 = 0）。**早期一版夹具在 `/api/chat` 缓存未命中时误触了一次真实决策链路**（H14 初版未 mock），发现后立即改为全量 mock 并重跑，其后所有实测未再调用 LLM |

---

## 0. 总体结论

**平台后端"鉴权主链路"比文档写的更稳（身份只取服务端会话、会话 IDOR/路径穿越/SQL 注入被守住、Gate 幂等单/多进程都对），但"权限边界"和"数据边界"各有一处被打穿：KB 写能力被 REST 接口绕过人工确认闸门（analyst 可写/删/投毒知识库）；查询缓存不按库隔离（用户在图上的选库在缓存路径被忽略，静默返回另一个库的数据）。此外审计表 332 行"操作人"列 100% 为空、命中/统计四套口径互相对不上，事后无法追责。**

实测事实（均有夹具输出，见 §0.2 与各条目）：

1. **P0 · KB 写权限越权 + 闸门旁路**：`analyst`（文档明示"可做写操作：无"）可以 `POST /api/kb/promote` 沉淀任意问题→任意 SELECT，且 `verified=1`；可以 `DELETE /api/kb/patterns/<id>` 删除 `boss` 角色的沉淀——实测 `200` 且库行消失。`/api/kb/promote`、`DELETE /api/kb/patterns/<id>` 完全不经过 `gate.Gate`（`WRITE_PLUGINS` 里的 `kb` 只对对话链路生效）。
2. **P0 · 缓存跨库串数据**：`_try_cache()` 固定传 `db_hint=None`（`server.py:654`），`QueryCache.lookup()` 在 `db=None` 时不过滤库（`qcache.py:358`）。实测同一问题在两个库各有沉淀时，请求带 `db=excel_import` 仍命中 `demo_aftersale` 的 SQL 并执行，返回另一个库的数字——与 `KNOWLEDGE_CACHE.md:168`"跨库不共享，按 db 隔离"直接矛盾。
3. **P0 · 免口令 boss 会话**：`GET /quick?role=boss`（默认 `PLATFORM_DEMO_LOGIN=1`）不校验 Host/Origin，只按 `client_address` 判 loopback，**GET 即签发 boss 会话 Cookie**。实测伪造 `Host: attacker.example:8877` 访问仍 `302 + Set-Cookie`，随后 `/api/role` 返回 `role=boss`（DNS rebinding 可行）。若按 README 建议用同机 nginx 反代对公网部署，所有远程请求的 `client_address` 都是 `127.0.0.1`，loopback 判定直接失效。
4. **P1 · 审计不可归因**：真实库 `audit` 332 行，`user_id/dept/role/error_code` **非空 0 行**——schema 迁移出了这 4 列（`store.py:222-233`），但 `add_audit()` 的 INSERT 从不写它们（`store.py:627`）。登录成功/失败/被锁、读查询、缓存命中均无法回答"谁干的"。
5. **P1 · 待确认项僵尸**：`claim()` 先把记录改成 `EXECUTING` 再执行；执行中崩溃/异常后没有恢复入口，`expire_confirm()` 只扫 `PENDING`。实测重启后该 pid 永远返回"正在执行中，请勿重复提交"，且不出现在 `/api/pending`，7 天后被 `prune_confirm` 静默删除。
6. **P1 · 统计口径四分五裂**：同一份 `%TEMP%` 副本里 `turn_trace=21 / usage_log=222 / audit=356 / cache_event=19`；看板 `stats_overview` 只读 `turn_trace`（21 轮），`stats_report` CLI 同口径输出"21 轮对话"，而真实调用 222 次；`audit(cache_hit)=38` 但 `cache_event=19`；`clarify` 分支只写 messages+audit、**漏写 usage_log**（实测增量 `{messages:+1, audit:+1, usage_log:0}`）。
7. **P1 · 会话吊销缺失**：登出只删当前 token（同账号另一 token 仍 `200`）；自助改密后旧 token 仍 `200`（`H6`）。会话被劫持后改密+登出都无法把攻击者踢下线。
8. **P1 · 账号锁定 DoS**：登录失败计数 key 含 `u:<uid>`（`server.py:1546`），而 `/api/users` 未登录即可拿到 4 个 uid（`server.py:1437-1440`）——攻击者每 5 次错误口令即可把 `u_boss` 锁 300 秒，反复操作可长期锁死老板账号（无需知道口令）。
9. **C（正向）**：Gate 幂等实测成立——16 线程点同一条确认，插件真实执行 **1 次**、15 个请求拿到"正在执行中"；跨进程（2 进程）同时 `claim` 恰好 1 个成功；重启后待确认项仍在（落库生效）；4 进程同时启动老库迁移未把 `uq_qp` 退化成非唯一索引；32 线程 3840 次写 0 锁错误；3 进程 900 次写 0 `database is locked`。
10. **S（正向）**：请求体伪造 `user_id` 无效（`H10`）；会话读/列表/导出/删除 IDOR 全部 `403`（`H11`）；待确认项别人看不到也点不了（`H9`）；`picked_db` 非法库名被 catalog 白名单洗掉（`H14`）；路径穿越无入口（`H11`）；Store 全部参数化 SQL，未发现注入点。

严重度分布：**P0 × 3、P1 × 6、P2 × 9**（见 §6）。

---

## 0.1 复现夹具（全部在 `%TEMP%`，仓库零残留）

隔离方式统一采用 `platform_app/tests/selftest_sql_disclosure.py:10-11,37-44` 的既有玩法：
`sqlite3 backup` 把真实库只读复制到 `%TEMP%` → `storemod.Store = lambda path,*a,**k: tmp_store` → 再 `import platform_app.server`（`server.py:47-50` 模块级 `STORE/GATE/CACHE` 即指向副本）。HTTP 夹具另起进程内 `BoundedHTTPServer(("127.0.0.1", 8877))`，跑完 `shutdown()`；`PLATFORM_TRANSCRIPT_DIR` 指向 `%TEMP%`，JSONL 冷存档不落仓库。

| 夹具 | 绝对路径 | 作用 | 关键实测 |
|---|---|---|---|
| 只读库结构/口径 | `%TEMP%\audit_db_inspect.py`、`%TEMP%\audit_db_auditfill.py` | 真实库 `mode=ro` 统计表结构、行数、审计归因、口径差 | 见 §0 第 4/6 条 |
| 进程内核心 | `%TEMP%\audit_s1_core.py` | Gate 并发/僵尸/持久化、缓存跨库、时间隔离、单轮写事务数、32 线程压测、audit 列 | §1-S01/S02、§2-C01~C06 |
| HTTP 层 | `%TEMP%\audit_s2_http.py` | 8877 端口进程内服务；未登录接口、/quick、CSRF 分支、Cookie、登出/改密、审计/知识库越权、confirm 归属、body 身份、IDOR、promote 投毒 | §1-S01~S08 |
| 多进程 | `%TEMP%\audit_s3_multi.py` | 4 进程同时迁移、2 进程抢同一 pid、3 进程并发写、统计口径、`stats_report` CLI | §2-C01~C08 |

运行方式（示例）：
```powershell
$env:PYTHONIOENCODING="utf-8"
cd E:\dify实战\agent-plugins
& "E:\dify实战\excel2mysql\.venv\Scripts\python.exe" "$env:TEMP\audit_s2_http.py"
```
夹具脚本与临时 DB 只存在于 `C:\Users\Lenovo\AppData\Local\Temp\dsh-eBeZnu\` 下，未写入仓库、未改动 `data/platform/platform.db`。

---

## 1. 可触发的安全缺陷清单

### S-01【P0】知识库写能力越权 + 人工确认闸门被 REST 接口旁路

**位置**
- 权限矩阵：`rbac.py:10-17`（`analyst/cs/ops` 都含 `kb`）、`rbac.py:28-33`（`analyst` 有 `kb` 页面）
- 页面即权限：`server.py:1393-1400`（`_allowed_page` 只把 `/api/kb/` 前缀映射成 `kb` 页面，**读页面权限同时成了写接口权限**）
- 旁路接口：`server.py:1629-1661`（`POST /api/kb/promote`）、`server.py:1689-1692`（`DELETE /api/kb/patterns/<id>`）
- 闸门本该覆盖 kb 写：`gate.py:44`（`WRITE_PLUGINS={"dml","e2s","kb"}`）、`gate.py:47-50`（只有 `search/status` 免确认）

**复现（HTTP，请求构造）**
```http
# 1) 本机快捷登录 analyst
POST /api/login/demo  {"role":"analyst"}          -> 200 + Set-Cookie: agent_sid=...
# 2) 读别的角色的沉淀（含 SQL）
GET  /api/kb/patterns                              -> 200，items 里含 scope=boss 的条目
# 3) 跨角色删除 boss 的沉淀
DELETE /api/kb/patterns/46                         -> 200 {"ok":true}
# 4) 任意问题 -> 任意 SELECT 沉淀，且 verified=1
POST /api/kb/promote {"question":"老板工资这个问题的答案",
                      "db":"excel_import",
                      "sql":"SELECT id FROM excel_import.04_fact_order LIMIT 3"}
                                                   -> 200 {"ok":true,"pattern_id":47}
```
**实测输出（夹具 `audit_s2_http.py` H8/H12）**
```
analyst GET /api/kb/patterns status=200 条数=23 含 boss 条目=True
  泄漏字段: question='老板口径专用问题' sql='SELECT manager_only_col FROM excel_import.04_fact_order'
analyst DELETE /api/kb/patterns/46 -> status=200 ok=True
删除后该行是否还在: False （False = 跨角色删除成功）
analyst promote -> status=200 ok=True pattern_id=47
之后同角色问这句是否直接命中该 SQL: True | matched_by: exact
```
**影响**：`ROLES_AND_DASHBOARD.md:29,33` 明确写 analyst"可做写操作：无"、"kb 导入会写库，仍必须过人工确认闸门"。实际 analyst/cs/ops 只要拥有 `kb` 页面即可新增/删除/污染知识库，且自己沉淀的 `verified=1` 模式会被所有 `kb` 页面角色看到（`store.top_patterns` 无 scope 过滤，见 S-06）。污染后的错误 SQL 会被同角色缓存命中直接执行（`_try_cache` 跳过 LLM），属于"看起来对的错答案"。
**建议修复**：把 kb 写接口纳入闸门（或独立 `kb_admin` 权限）：`promote` 走 `GATE.put` + 二次确认；`DELETE` 校验 `pattern.scope == user.role` 或仅 `boss`；`_allowed_page` 拆成"页面可读"与"资源可写"两套规则；`ROLE_PAGES` 增加写权限维度。

---

### S-02【P0】查询缓存不按库隔离：用户显式选库在缓存路径被忽略，静默返回别的库数据

**位置**：`server.py:654`（`_try_cache(..., db_hint=None, ...)` 恒传 None）、`server.py:246-320`（命中即执行 `pat["db"]`/`pat["sql_text"]`）、`qcache.py:342-380`（`lookup()` 在 `db=None` 时调 `store.list_query_patterns(db=None)` → 不过滤库）、`store.py:1044-1060`；选库只在 LLM 分支生效：`server.py:712-726`。

**进程内复现（`audit_s1_core.py` §4）**
```python
# 同一问题 Q，在 excel_import / demo_aftersale 各沉淀一条（同角色 boss）
CACHE.harvest(Q,"excel_import",SQL_A,...); CACHE.harvest(Q,"demo_aftersale",SQL_B,...)
handle_chat(sid, Q, user={"id":"u_boss","role":"boss"}, picked_db="excel_import")
```
**实测输出**
```
lookup(db=None) 命中 : demo_aftersale | matched_by: exact
handle_chat(picked_db=excel_import) -> cache_hit: True | 返回 db: demo_aftersale
实际执行 SQL 的 db  : ['demo_aftersale']
SQL: ['SELECT b FROM demo_aftersale.03_fact_ticket LIMIT 5']
```
**HTTP 复现（`audit_s2_http.py` H15）**
```
POST /api/chat {"text":"<同一问题>","db":"excel_import"} -> server 端返回 db=demo_aftersale cache_hit=True
实际执行: [{'sql': 'SELECT b FROM demo_aftersale.03_fact_ticket LIMIT 5', 'db': 'demo_aftersale'}]
```
**影响**：`demo_aftersale` 与 `excel_import` 同时在 catalog 里，同一句问题（如"各城市订单数"）在两个库都有沉淀时，谁 `hit_count` 高就返回谁；用户在库选择器里的选择被静默丢弃。错数不报错，直接进 `messages.meta`、审计与统计。也违反 `KNOWLEDGE_CACHE.md:168`"跨库不共享"的承诺。
**建议修复**：`_try_cache(..., db_hint=(picked_db or DEFAULT_DB))` 并把 db 作为 `lookup()` 的硬过滤条件；`lookup()` 增加 `db` 必填参数（`None` 时拒绝或限定 `db=DEFAULT_DB`）；补 selftest：同问题双库沉淀 + 显式选库必须命中指定库。

---

### S-03【P0】默认开启的"本机快捷登录"：GET 即签发 boss 会话、不校验 Host、反代下 loopback 判定失效

**位置**：`server.py:1410-1426`（`GET /quick?role=boss` 直接 `create_web_session` + `Set-Cookie`）、`server.py:1214-1234`（`POST /api/login/demo`）、`server.py:1179-1187`（默认开）、`server.py:1190-1192`（只按 `client_address` 判 loopback）、`server.py:1363`（用 `Host` 只做 CSRF 比对，无白名单）；`README.md:18-20,82`。

**复现（HTTP）**
```powershell
# 1) 浏览器/脚本的"图片式"GET，无 Origin/Referer
GET /quick?role=boss                     -> 302 Location:/ ; Set-Cookie: agent_sid=...
# 2) 伪造 Host 模拟 DNS rebinding（域名解析到 127.0.0.1）
GET /quick?role=boss   (Host: attacker.example:8877)   -> 302 + Set-Cookie
GET /api/role          (Host: attacker.example:8877, 带上面 cookie) -> 200 role=boss
```
**实测输出（`audit_s2_http.py` H2）**
```
Host: attacker.example（模拟 DNS rebinding）-> status=302 cookie=suMXK6***
用该 cookie 访问 /api/role（Host 仍是攻击者域）-> status=200 role=boss
```
**影响**：平台默认监听 `127.0.0.1`，但（a）浏览器内任意站点可用 `<img>/<script>` 触发 `/quick` 完成"登录 CSRF"，把受害者浏览器登成 boss；（b）攻击者域名 rebinding 到 127.0.0.1 后可跨站读取（Host 校验缺失，`_is_loopback` 只看连接来源 IP）；（c）按 README 建议同机 nginx 反代对外部署时，远程请求的 `client_address` 恒为 `127.0.0.1`，`/quick?role=boss` 与 `/api/login/demo` 对公网**全部可用**——等于无口令接管老板（写权限 + 全部页面）。
**建议修复**：`/quick` 改为 POST + Origin 校验 + 一次性 nonce；所有请求校验 `Host` 白名单（含端口）；loopback 判定改为"无 `X-Forwarded-For` 且 peer 是回环"并显式支持反代信任配置；生产默认 `PLATFORM_DEMO_LOGIN=0`（文档不能只写"对外部署时设 0"，默认值必须是安全值）。

---

### S-04【P1】CSRF 护栏 `_cross_site()` 存在 fail-open 分支（`Origin: null`、忽略端口、不校验 Content-Type）

**位置**：`server.py:1344-1364`。缺口：`origin` 解析后 `netloc` 为空（`Origin: null`）→ `return False`（放行）；`netloc.split(":")[0]` 与 `Host.split(":")[0]` 比对**忽略端口**；`_body()`（`server.py:1318-1342`）不校验 `Content-Type`，任何 `text/plain` body 只要 JSON 合法就会被执行业务。

**复现（HTTP）**
```
POST /api/login/demo {"role":"boss"}  + Origin: null          -> 200 + Set-Cookie（放行）
POST /api/login/demo {"role":"boss"}  + Origin: http://127.0.0.1:9999 -> 200（同主机异端口放行）
POST /api/login/demo {"role":"boss"}  + Origin: http://evil.example   -> 403（护栏正常分支）
```
**实测输出（`audit_s2_http.py` H3）** 同上。`SameSite=Strict` 会挡住多数跨站 Cookie 携带，是同主机异端口/`Origin:null` 之外的最后一道防线；但"本机同主机其他端口服务被攻陷/恶意本地页面"场景下 Cookie 仍会随请求发送（SameSite 按 registrable domain 判定，端口不参与）。
**影响**：`/api/confirm/<pid>`（真实写库）、`/api/chat`、`/api/kb/*` 等 POST/DELETE 均可被同主机异端口页面或沙箱 iframe（`Origin:null`）构造；一旦配合 S-03 的演示登录，等价于远程写库入口。
**建议修复**：`Origin:null`/空 netloc 一律拒绝；比对比 `Host` 时保留端口（或维护显式允许的来源列表）；强制 `Content-Type: application/json`；写接口增加一次性 CSRF token（双提交 Cookie）。

---

### S-05【P1】审计不可归因：`audit` 表操作人 4 列 100% 为空，`add_audit()` 从不写入

**位置**：`store.py:222-233`（迁移补 `audit.user_id/dept/role/error_code`）、`store.py:615-630`（INSERT 只写 `session_id,plugin,action,params,ok,detail,elapsed_ms,created_at`）、`server.py:611,697,747,819,851,1126,1142,1169,1569` 等 9 处调用点都不传 operator（仅 `do_confirm` 两处传 `operator=`，且只塞进 `params._operator`）。

**只读实测（`audit_db_auditfill.py`）**
```
audit 总行数: 332
  audit.user_id 非空行数: 0
  audit.dept    非空行数: 0
  audit.role    非空行数: 0
  audit.error_code 非空行数: 0
登录类审计: login 52 条 / login_demo 17 条 / login_failed 23 条 / login_blocked 3 条 —— user_id 全空
```
**影响**：`ROLES_AND_DASHBOARD.md:92-101` 宣称 audit 层记录"谁确认的、什么时候"；实际只能从 `params` 里偶尔看到 `_operator`。生产事故无法定位责任人；登录爆破（23 次失败）无法关联到账号；写操作审计只能靠 `session_id -> sessions.user_id` 二次推断，而 `sessions.user_id` 还有 62/124 为空（见 C-09）。等保/审计合规上属于"审计记录不完整"。
**建议修复**：`add_audit()` 增加并必写 `user` 参数（登录事件写 uid、业务事件写会话用户），INSERT 补齐 4 列；补一条测试断言 `audit.user_id` 非空；`/api/audit` 返回字段直接用列而不是解析 JSON。

---

### S-06【P1】跨用户/跨角色读：`/api/audit`、`/api/stats/*`、`/api/kb/patterns` 无归属过滤

**位置**
- `server.py:1478-1479` `/api/audit` → `store.list_audit()`（`store.py:657-661`，无 user/role 参数，`LIMIT 100` 最近全员）
- `server.py:1486-1497` `/api/stats/*` → `store.top_questions/failure_breakdown/intent_hotspots`（`store.py:938-971`，`GROUP BY question` 全员原始问题文本）——`analyst` 有 `dashboard` 页面（`rbac.py:29-32`）
- `server.py:1502-1505` `/api/kb/patterns` → `store.top_patterns()`（`store.py:1164-1171`，无 scope 过滤）
- `server.py:1519-1521` `/api/kb/harvest` → `store.harvest_stats()`（采集监控，`HARVEST_MONITOR.md:101` 写"老板专享"，但 `/api/kb/` 前缀映射到 analyst 也有的 `kb` 页面）
- 页面权限粗粒度：`server.py:1395-1396`

**复现（HTTP）**
```
POST /api/login/demo {"role":"ops"}   -> token
GET  /api/audit                       -> 200，含 session_id=<boss 会话> 的 read 审计行（问题原文 + SQL）
POST /api/login/demo {"role":"analyst"} -> token
GET  /api/audit                       -> 403（页面级拦截正确）
GET  /api/kb/patterns                 -> 200，含 scope=boss 条目的 question + sql_text
```
**实测输出（`audit_s2_http.py` H7/H8）**
```
ops GET /api/audit status=200 条数=100 含 boss 会话审计行=True
该行内容: {"session_id":"s_1795236758444_fe8f","plugin":"nl2s","action":"read",
           "params":"{\"question\":\"boss 查的敏感问题\",\"sql\":\"SELECT secret FROM x\"...}"}
analyst GET /api/kb/patterns status=200 条数=23 含 boss 条目=True
```
**影响**：运营能看到老板的问题原文/SQL、登录失败记录；分析能看到全体用户高频问题原文；分析能读老板沉淀 SQL。数据虽然"只读"但泄露业务问题与表结构，且这些接口的页面授权是"前缀即权限"，把 `kb` 读页面升级成了 `kb` 管理面（见 S-01）。
**建议修复**：`list_audit`/`top_questions`/`top_patterns` 增加 `viewer_role/user_id` 过滤（boss 全量、其他角色仅本角色/本人）；`/api/audit` 按 `session_id` 归属过滤；`/api/kb/harvest` 归入 `monitor` 页面（仅 boss）。

---

### S-07【P1】账号锁定 DoS：未登录可枚举 uid，失败计数按 uid 计数 → 可远程锁死任意账号

**位置**：`server.py:1542-1566`（`keys=("u:"+uid,"ip:"+addr)`，失败 5 次锁 300s）、`auth.py:184-241`（`LoginThrottle` 进程内）、`server.py:1437-1440`（未登录 `GET /api/users` 返回 4 个 uid）。

**复现（HTTP）**
```
GET  /api/users                              -> 200 {"users":[{"id":"u_boss","name":"张总"},...]}
# 攻击者无需知道口令，循环 5 次错误口令：
POST /api/login {"user_id":"u_boss","password":"x"} ×5 -> 第 5 次 429 "账号已锁定 300 秒"
# 300s 内即使输入正确口令：
POST /api/login {"user_id":"u_boss","password":"<正确>"} -> 429 限速中，剩余 N 秒
```
**影响**：可低成本反复锁死 boss/任意账号（每 5 分钟 5 个请求），属于可用性攻击；且 `LoginThrottle` 是进程内状态，多实例部署时每实例计数独立，防护进一步变弱。
**建议修复**：失败计数拆成"IP 维度强锁 + 账号维度只做延迟/验证码"；未登录 `/api/users` 只返回角色标签不返回 uid（登录页只需"选角色"）；锁定状态外置（Redis）并支持管理员解锁。

---

### S-08【P1】会话生命周期不闭环：登出只吊销当前 token、改密不失效既有会话

**位置**：`server.py:1576-1583`（`/api/logout` 只删当前 cookie token）、`store.py:887-891`（`delete_web_session(token)` 无按 user 删除）、`server.py:1236-1262`（`/api/password` 改密后无会话吊销）、`store.py:849-859`（每次登录新建 token，旧 token 保留）。

**复现（HTTP）**
```
# 同一账号登录两次得到 token1/token2
POST /api/logout（带 token1） -> 200；token1 再用 -> 401（正常）
token2 再用 /api/role         -> 200   ← 旧会话未吊销
# 改密
POST /api/password {"new_password":"...","confirm":"..."} -> 200
改密前的 token 再访问 /api/role -> 200  ← 会话未失效
```
**实测输出（`audit_s2_http.py` H5/H6）** 同上。
**影响**：token 泄露后，受害者"登出"或"改密"都无法把攻击者踢下线；没有"我的登录设备/吊销全部会话"入口；改密接口不强制旧口令（仅当显式传 `old_password` 才校验，`server.py:1236-1252`），会话被劫持即可永久改密接管。
**建议修复**：改密/重置口令后 `DELETE FROM web_session WHERE user_id=?`；提供"吊销其他会话"接口；改密强制要求旧口令或二次验证；会话表增加设备/UA 字段供审计。

---

### S-09【P2】错误信息与日志泄露（内部异常文本、访问日志含完整 query、审计参数明文 SQL）

**位置**：`server.py:703-706`（`return {"ok": False, "error": str(e), "answer": "调度出错：%s" % e}`）、`server.py:1141-1146`（`do_confirm` 异常 `str(e)` 回前端）、`server.py:1199-1200`（`log_message` 记录含 query 的 `requestline`，`/api/kb/lookup?q=<用户原话>` 会进 stderr 日志）、`store.py:627-630`（audit params 存原始 SQL/问题）。
**实测**：`GET /api/stats/summary?days=abc` → `500 {"error":"服务内部错误","err_id":"..."}`（这是好的，未泄栈）；但早期夹具里 `/api/chat` 异常时前端直接收到 `调度出错：'dict' object has no attribute 'ok'`——即真实运行时异常文本会回显。日志中可见 `GET /api/sessions/..%2f..%2fetc%2fpasswd HTTP/1.1 403`，证明完整请求行（含 query）入日志。
**影响**：内部类型/路径信息外泄；用户问题原文进运维日志（聊天类数据本应只在脱敏 transcript 中）。**修复**：业务异常统一返回 `err_id`，细节只进日志；访问日志只记 `path` 不记 query；`/api/kb/lookup` 的 q 打码/不入日志。

### S-10【P2】未登录接口暴露面偏大：`/api/health`（插件清单+熔断状态）、`/api/users`（账号名单）
`server.py:1427-1440` 两个接口均无需登录。`/api/users` 已裁到 `id/name`（比旧版少，`README.md:1435-1436` 注释），但仍泄露组织成员与 uid（S-07 攻击面）；`/api/health` 返回插件清单、`problems`（插件加载错误可能含路径）、LLM 熔断全量状态。**修复**：`/api/users` 只返回登录页所需的 role 标签；`/api/health` 拆公开探活（仅 ok）与运维详情（需登录/本机）。

### S-11【P2】Cookie/安全响应头：默认无 `Secure`、无 HSTS/X-Content-Type-Options
`auth.py:166-176`（`cookie_secure()` 需显式 `PLATFORM_COOKIE_SECURE=1`，默认关；`README.md:18` 仍是 http 本机）；实测 `Set-Cookie: agent_sid=<token>; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200`（无 `Secure`、无 `__Host-` 前缀）。`_send_json/_send_html/_send_text` 未设 `X-Content-Type-Options: nosniff`、`Referrer-Policy`。**影响**：若按文档以 HTTP 暴露到内网/反代未强制 TLS，Cookie 明文传输；MIME 嗅探/引用来源泄露风险。**修复**：默认 `Secure`（本机调试显式关）；补安全响应头；文档写清 TLS 前置条件。

### S-12【P2】`/api/kb/promote` 的 SQL 校验边界需明确（非注入，但可"借库读"）
`server.py:1646-1655` 用 `plugins.nl2s.api.guard(sql,100,db=db,extra_dbs=extra_dbs())`，只保证"单条 SELECT + 补 LIMIT + FROM/JOIN 的库在 allowed_dbs"。也就是说 analyst 可以把 `SELECT ... FROM <其他已配置库>.<表>` 沉淀成本角色问题答案（`guard.check_scope` 只限制库不限制表）。当前 `ROLE_DBS` 全为 `None`（`rbac.py:39-44`）→ `can_use_db` 恒真，等于"可读任意已配置库"。**影响**：与 S-01 同源（库级权限尚未收紧），一旦未来加行级权限，此接口是旁路。**修复**：promote 增加 `can_use_db` 之外的"表级白名单"校验；`ROLE_DBS` 收紧后必须同步检查 promote。

---

## 2. 并发与一致性

### C-01 Gate 确认幂等：**实测成立**（单进程 + 跨进程）
`gate.py:136-156` → `store.py:688-711`（`UPDATE ... WHERE status='PENDING' AND expires_at>?` 原子抢占）。
- 16 线程同时 `do_confirm` 同一 pid：插件真实执行 **1 次**，1 个成功、15 个返回"这条操作正在执行中，请勿重复提交"，最终 `confirm_task.status=SUCCEEDED`（`audit_s1_core.py` §1）。
- 两个独立 `Store`（等价双进程）同时抢同一 pid：`[('A', True, ''), ('B', False, '正在执行中')]`（§3）。
- 真双进程（`audit_s3_multi.py` §B）：`['CLAIM True', 'CLAIM False ALREADY_EXECUTING']`，恰好 1 个成功。

### C-02 Gate 重启持久化：**实测成立**
`gate.py:110-111` 落 `confirm_task`；`audit_s1_core.py` §3：新建 `Store`+`Gate` 指向同一文件，`get(pid)` 仍返回 `PENDING`；`selftest_gate_persist.py` 已覆盖。**文档仍写"内存队列、重启丢失"**（见 §8 漂移）。

### C-03【P1】Gate 僵尸：执行中崩溃后 `EXECUTING` 永不恢复，且不可重试、最终静默消失
`gate.py:136-156`（先改 `EXECUTING` 再执行）、`store.py:688-711`（只从 `PENDING` 迁移）、`store.py:752-759`（`expire_confirm` 只扫 `PENDING`）、`store.py:761-774`（`prune_confirm` 7 天后删非 PENDING）。
**实测（`audit_s1_core.py` §2）**
```
抢占成功: True
重启后再确认: False | 原因: 这条操作正在执行中，请勿重复提交
TTL 到期扫描标记条数: 0 （只处理 PENDING）
该记录状态: EXECUTING | /api/pending 会列出它吗: False
→ EXECUTING 无任何超时/重试/回滚入口，只能等 prune_confirm 7 天后静默删除
```
**现实触发路径**：`do_confirm` 在 `dispatch.run` 之后、`GATE.finish()` 之前先做 3 次写库（`server.py:1123-1136`）；任一写库抛异常会走 `except` 把状态落 `FAILED`（此时数据库可能**已写成功**，`server.py:1141-1145`），若进程在中间崩溃则留下 `EXECUTING` 僵尸——用户重试被"正在执行中"挡住，无法判断写没写。
**修复**：`claim` 记录 `started_at`，增加"EXECUTING 超时（如 2×dispatch 超时）→ UNKNOWN/FAILED 并允许重新发起"；`finish` 移到业务写库之前或改为 `try/finally` 第一优先；写操作结果不确定时提示用户去业务库核对，并提供管理端强制收口。

### C-04【P2】SQLite 单写者吞吐：**实测无锁错误，但不是并发瓶颈的答案**
`store.py:319-352`（单连接 + `RLock` + WAL + `busy_timeout=30000`）。
- 32 线程 × 60×(add_message+add_audit)=3840 写事务：**483ms，0 错误，≈7952 写事务/秒**。
- 3 进程 × 300 消息写同一库：**312ms，0 `database is locked`，≈2884 写/秒**。
- 4 进程同时启动 `Store`（老库唯一索引迁移）：4 轮 × 4 进程全部 `exit=0`，`uq_qp` 保持 `UNIQUE(question_norm,db,scope)`，无降级告警。`_migrate_unique_scope` 的"失败即静默退化非唯一索引"（`store.py:270-281`）本次未触发，但仍是风险路径（P2）。
**结论**：单机单进程下 SQLite 不是吞吐瓶颈；真正的问题是**每轮对话写事务次数太多**（C-05）。

### C-05【P2】单轮对话 7 次独立写事务 + 5 张日志表，事务边界不统一
`audit_s1_core.py` §6 实测（缓存命中路径 + HTTP 层）：
```
handle_chat 内 Store 方法调用: {'add_message':2,'bump_pattern':1,'add_cache_event':1,
                               'add_audit':1,'log_usage':1,'add_turn_trace':1}
加上 HTTP 层 transcript.record_turn 后共 7 次独立写事务；另有 1 次 JSONL 文件追加
```
每轮还可能有 `get_web_session` 的 `last_seen` 更新（`store.py:877-882`，读路径触发写）。`add_message` 与 `add_audit`/`log_usage`/`add_turn_trace` 各自独立事务（`store.py:452,615,894,487`），崩溃时会出现"有消息无审计"或"有轨迹无 usage"的部分记录。**修复**：一次对话的元数据用单事务（`Store.record_turn()` 聚合）；审计/usage 改异步批量（文档 `并发问题报告.md:247` 已建议）；`get_web_session` 的 `last_seen` 用内存节流后再落库。

### C-06【P2】进程内共享可变状态无锁/不可跨实例：`CLARIFY`、`LOGIN`、`_FALLBACK`、LLM 熔断
- `server.py:415-416,482-505`：`CLARIFY` 普通 dict，多线程 `_remember_clarify/_take_clarify` 无锁；重启丢失（注释自认）；多实例不共享。
- `auth.LoginThrottle`（`auth.py:184`）进程内，多实例各算各的（S-07 放大）。
- `server.py:74-86` `_FALLBACK` 有锁但进程内；`FALLBACK_BUDGET` 多实例时总预算翻倍。
- `orchestrator/llm` 熔断器进程级单例（`docs/并发问题报告.md:130-154` 已记录）——一人失败全员连坐。
**影响**：单机够用；水平扩展/多实例部署时行为不一致（幂等靠 DB 已解决，限流/澄清/熔断仍是内存态）。**修复**：把这几类状态外置（Redis）或明确"单实例"红线并在启动时拒绝多实例（文件锁）。

### C-07【P1】统计口径竞争：四套日志 + clarify 漏记，看板失真
**位置**：`store.py:25`(audit)/`:48`(usage_log)/`:110`(cache_event)/`:123`(harvest_log)/`:150`(turn_trace)；`server.py:508-545`（clarify 分支只 `add_message`+`add_audit`，无 `log_usage`，与 `_answer_metric:460`、`_try_cache:316`、`_try_kb_direct:219` 不一致）；`store.stats_overview:531`（读 turn_trace）、`usage_summary:907`（读 usage_log）、`cache_stats:1142`（读 cache_event）、`stats_report.py:43`（只读 turn_trace）。
**实测（`audit_s3_multi.py` §D，`%TEMP%` 副本）**
```
clarify 分支返回 needs_clarify: True
计数增量: {'messages': 1, 'audit': 1, 'usage_log': 0, 'turn_trace': 0, 'cache_event': 0}
同一份库：turn_trace=21 usage_log=222 audit=356 cache_event=19
stats_overview.turns=21  usage_summary.total=222  cache_stats.hits=19
audit(cache_hit)=38 但 cache_event=19（缓存流水少记 19 次）
stats_report CLI：运营看板 最近 365 天 21 轮对话   ← 真实调用 222 次
```
真实库同样成立：`audit=332 / usage_log=211 / turn_trace=8 / cache_event=17`。
**影响**：运营看板"轮数/路由命中/成本"按 turn_trace 算，只统计到 HTTP `/api/chat` 的 1/10 流量（指标/缓存/澄清/拒绝分支大多不写 turn_trace 或只写 usage_log）；"缓存加速比"两套数（cache_event vs audit）。看板数字不可用于 SLA/成本决策。
**修复**：定义单一事件源（建议 `turn_trace` 为唯一"轮"事实表，所有分支统一落轨迹；usage_log/audit/cache_event 为派生视图或异步审计）；clarify 补 `log_usage`；`stats_report` 明确口径并加自检（usage 与 trace 数量差告警）。

### C-08【P2】`_migrate_unique_scope` 失败即静默降级为普通索引
`store.py:249-281`：老库唯一键重建失败时 `DROP INDEX uq_qp` 后创建**非唯一**索引并只打 stderr。实测 4 进程并发启动未触发，但该路径一旦命中会让 `uq_qp` 失去唯一约束，`add_query_pattern` 的 `IntegrityError` 兜底失效，可产生重复沉淀（并发写入同一问题时）。**修复**：失败时拒绝启动/拒绝写入，或保留旧索引并告警，不做静默降级。

### C-09【P2】历史会话归属为空：62/124 会话语义不明
只读实测：`sessions` 124 行中 `user_id IS NULL` 62 行（升级前数据）。`server.py:1385-1390`（`_can_access_session`：owner 为 None 只有 boss 可访问）、`server.py:1031-1045`（`_owns_pending`：owner None → 非 boss 一律"不属于你"）。影响：用户升级后看不到自己旧会话；旧会话产生的 pending 只有 boss 能处理；`/api/pending` 对非 boss 恒空。**修复**：迁移时回填 owner（按旧 `user_id` 字段/审计推断）或明确提示"历史会话仅老板可见"并归档。

### C-10【P2】会话 `last_seen` 读路径写库（每 5 分钟一次/请求级抖动）
`store.py:861-885`：`get_web_session` 在 `last_seen` 超 300s 时执行 UPDATE。高并发下每个请求的鉴权都可能触发写事务；且 `expires_at` 固定 12h 不滑动续期（用户用满 12h 被强制重登）。**修复**：鉴权缓存（LRU/时间窗）+ 独立定时任务更新；明确续期策略。

---

## 3. 耦合清单（file:line + 调用图）

### K-01 模块级单例 + import 即碰真实库（最严重的耦合）
`server.py:46-50`：`STORE = storemod.Store(data/platform/platform.db)`、`GATE`、`CACHE` 在 **import 时**实例化；`Store.__init__` 立即 `executescript(SCHEMA)` + `_migrate` + `prune_*(...)`（`store.py:320-334`）。后果：任何 `import platform_app.server` 都会打开真实库、跑迁移/裁剪、写 `users.password_hash`（`store.py:379-387`）。
证据：既有测试必须"先建 tmp Store，替换 `storemod.Store` 后再 import server"（`platform_app/tests/selftest_sql_disclosure.py:10-11,37-44`）；而 `platform_app/tests/selftest_dbs_endpoint.py:34-36` 直接 `from platform_app.server import _dbs_payload, DEFAULT_DB` → 跑该 db 组测试即对真实库跑迁移/裁剪/seed。
**最小修复**：`Store/Gate/Cache` 改为 `create_app(db_path)` 工厂或 `main()` 内装配；路由层只依赖注入的 app 上下文。

### K-02 server.py：HTTP 层与业务/插件/SQL 执行纠缠（1839 行单文件）
业务与传输同文件：`Handler.do_GET:1403-1524`（122 行 if 链）、`do_POST:1527-1676`（150 行）、`do_DELETE:1679-1709`；业务函数 `handle_chat:572-870`、`do_confirm:1047-1146`、`do_cancel:1149-1171`、`_try_cache:246-320`、`_try_metric:508-545`、`_try_kb_direct:182-222`、`_answer_metric:419-469`、`_preview_write:100-132`、`_with_default_db:393-410`、`_intent_of:135-149`、`_looks_like_write:225-243`、`_harvest_if_good:888-953`。
其中 `_answer_metric`（`:425-428`）与 `_try_cache`（`:277-278`）在 server 层**直接重新实现"guard+执行插件 SQL"**，绕过 `orchestrator.dispatch` 的统一入口（插件执行有 2 套旁路）；`_preview_write` 直接 `odispatch.run`；`_with_default_db` 直接改写给 LLM 的提示词（业务规则藏在 HTTP 文件）。
调用图（核心请求）：
```
Handler.do_POST /api/chat (server.py:1596)
 ├─ STORE.add_message(user) (452)
 ├─ handle_chat (572)
 │   ├─ rbacmod.allowed_plugins (rbac.py:54)
 │   ├─ _take_clarify (489) ── CLARIFY dict (415)
 │   ├─ _try_metric (508)      → plugins.nl2s.metrics.candidates → _answer_metric (419)
 │   │                              → plugins.nl2s.api.guard/execute (旁路 dispatcher)
 │   ├─ _try_cache (246)       → qcache.QueryCache.lookup (qcache.py:342)
 │   │                              → store.list_query_patterns (1044)
 │   │                              → plugins.nl2s.api.guard_and_execute (旁路)
 │   ├─ _try_kb_direct (182)   → plugins.kb.plugin.run (旁路 dispatcher)
 │   ├─ orch.handle (orchestrator/main.py) → dispatch.run → plugins/*
 │   ├─ GATE.needs_confirm (gate.py:59) / GATE.put (91) → store.put_confirm (668)
 │   └─ STORE.add_message / add_audit (615) / log_usage (894) / _harvest_if_good (888)
 └─ transcript.record_turn (transcript.py:198)
      ├─ build_trace (111) → store.add_turn_trace (487)
      └─ _append_jsonl (178) → %TEMP%/data transcripts
```

### K-03 store.py 与具体表 schema 绑定（schema 变更必须改多处）
- `_migrate` 硬编码表/列：`store.py:222-233`
- `_migrate_unique_scope` 硬编码索引名 `uq_qp`：`store.py:249-281`
- `stats_overview` 硬编码 `turn_trace` 列清单：`store.py:544-546`
- `add_turn_trace` 的 `_TRACE_FIELDS` 元组：`store.py:478-485` + INSERT 拼 SQL `:506-509`
- `write_audit` 硬编码 `action LIKE 'write%'`：`store.py:978`
- `find_sql_for_question` 硬编码 `JOIN harvest_log/query_pattern`：`store.py:1103-1107`
- `_confirm_row` 硬编码 JSON 列 `("params","preview","result")`：`store.py:308`
- `list_confirm` 硬编码状态字面量 `PENDING`：`store.py:737`
- `_seed_users` 硬编码 4 个演示账号/部门/角色：`store.py:373-378`
**后果**：加一个轨迹字段要同时改 SCHEMA、`_TRACE_FIELDS`、`transcript.build_trace`（3 处，见 R-02）；改 confirm 状态机要同步 `gate.py`+`store.py`+`server.py`。

### K-04 插件名/参数/默认库硬编码（实测字面量统计）
| 文件 | 插件名字面量行数 | 典型位置 |
|---|---|---|
| `server.py` | **31 行** | `_preview_write:113,125`、`_intent_of:137-140`、`_try_kb_direct:191,194`、`_try_metric:516-517`、`_dbs_payload:381-382`、`handle_chat:714,720,732,767,781`、`_harvest_if_good:907`、`do_confirm:1058,1087,1100`、`do_cancel:1155`、`/api/kb/promote:1647` |
| `rbac.py` | 6 行 | `ROLE_PLUGINS:10-17`、`ROLE_TASKS:20-25` |
| `gate.py` | 3 行 | `WRITE_PLUGINS:44`、`CONFIRM_EXEMPT_MODES:47-50` |
| `qcache.py` | 1 行 | `harvest(..., plugin="nl2s"):432` |
默认库：`server.py:344` `DEFAULT_DB="excel_import"`、`_with_default_db:404`、`_dbs_payload:390`、`_known_dbs:347`；前端也硬编码 `db:"excel_import"`（`index.html:774,843`）。
参数名硬编码：`params["params"]["task"]` 在 `server.py:777,1056-1057,1134,1153-1154` 出现 4 次（`handle_chat`/`do_confirm`/`do_cancel`/`log_usage` 各解析一遍）；`mode` 值 `inspect/import/search/status` 散在 `gate.py:47-50`、`server.py:113,794`、selftest。

### K-05 跨模块反向 import / 分层穿透
| 方向 | 位置 | 问题 |
|---|---|---|
| store → auth | `store.py:370,792,809,827,850`（函数内 `from . import auth`） | 存储层反向依赖认证层（口令哈希/初始口令/常量） |
| transcript → orchestrator.llm | `transcript.py:81-86` `_model()` | 审计/记录层反查编排层模型配置 |
| server → plugins.*（函数内） | `server.py:194,276,355,381,382,422,516,586,927,1647` | HTTP/编排层直接 import 插件内部 api/metrics/guard/plugin，绕过 dispatch 契约 |
| server → orchestrator.* | `server.py:32-36` | 平台层依赖编排层内部函数 `orch._find_record`（下划线私有，`server.py:1076`、`_preview_write:109` 直接用） |
| platform_app.analysis → orchestrator | `analysis.py:10` | 兼容层再导出，形成 platform→orchestrator 依赖 |
| plugins/nl2s/metrics → 不能 import platform | `plugins/nl2s/metrics.py:288-301` 注释"不能 import 平台层"，于是 `_catalog_version` 复制 `qcache.data_version` | 分层约束导致重复实现（R-03） |
| 外部包 → platform store | `api-gateway/gateway.py:103` `from platform_app.store import Store` | 外部网关把平台 Store 当通用库，schema 变更会连带破坏 |

### K-06 前端契约与后端页面前缀绑定
`server.py:1393-1400` 用 4 条前缀规则（`/api/kb/`→kb、`/api/audit`→audit、`/api/stats/`→dashboard、`/api/saved`→saved）把"页面名"当"资源权限"；前端按页面名调接口（`index.html:744-853`）。新增/改名接口必须同时改这两处语义，否则要么 403 要么绕过（S-01/S-06 根源）。

### K-07 测试与生产耦合（真实库被单测触碰）
`platform_app/tests/selftest_sql_disclosure.py` 需要 monkeypatch 工厂才能隔离（`:10-11`），`selftest_dbs_endpoint.py:34-36` 不隔离直接 `from platform_app.server import _dbs_payload, DEFAULT_DB` → 该 db 组测试一跑就对真实库做迁移/裁剪/seed。`tests/team/test_platform_smoke.py:24`、`test_kb_rbac.py:24`、`test_login_simple.py:21` 虽然 import 后会替换 `server.STORE`，但 **import 动作本身**已先执行了模块级 `Store(真实库)`（`server.py:47`）——迁移/`_seed_users`/`prune_*` 的真实库副作用已经发生，后面的替换来不及隔离。→ 违反"测试不碰生产库"。

### K-08 硬编码演示账号/角色映射两处
`store._seed_users`（`store.py:373-378`）与 `server.ROLE_USERS`（`server.py:1175-1176`）各维护一份 uid↔role；`rbac.py` 再维护角色→插件/页面/任务。加角色需改 3 文件。

---

## 4. 冗余清单

### R-01 五张"事件日志"表重叠，同一动作写 3~4 处
`store.py:25`(audit)/`:48`(usage_log)/`:110`(cache_event)/`:123`(harvest_log)/`:150`(turn_trace)。实测同一份库：`audit=332/356`、`usage_log=211/222`、`turn_trace=8/21`、`cache_event=17/19`、`harvest_log=66`。一次缓存命中在 `server.py:306-320` 同时写 message+audit+usage（+`qcache.record_hit` 写 cache_event，`qcache.py:398-401`），HTTP 层再写 turn_trace+JSONL。

### R-02 `turn_trace` schema 三份拷贝
`store.py:150-183`（CREATE TABLE）＋`store.py:478-485`（`_TRACE_FIELDS`）＋`transcript.py:140-169`（`build_trace` 字典键）。加/改一个字段要同步 3 处，漏一处即"字段不存在整条 INSERT 失败"（`store.py:226-230` 注释已记录过该事故）。

### R-03 `data_version` 两份实现
`qcache.py:318-332` 与 `plugins/nl2s/metrics.py:288-301`，算法相同（`catalog/<db>/_index.json` 的 mtime-size），因分层约束各写一份（metrics 注释自认）。两边一旦漂移，缓存版本与语义层锚点判断会不一致。

### R-04 Gate 状态机两套实现
`gate.py:91-187`（内存模式 `_pending` dict + status 字段）与 `store.py:668-774`（落库状态机 `PENDING/EXECUTING/...`）；`gate.py:142-187` 每方法都写"if store is not None ... else 内存版"，两套语义要同步维护（`selftest_gate_persist.py:118-124` 还要单独测内存模式）。

### R-05 知识库"列表/查询"三条不一致读路径
`store.list_query_patterns:1044-1060`（有 db/stale/scope 过滤，缓存路径用）、`store.top_patterns:1164-1171`（无 scope 过滤，`/api/kb/patterns` 用）、`store.get_pattern_by_norm:1062-1078`（scope=None 可跨角色）、`store.find_sql_for_question:1080-1110`（又一套 SQL 关联）。`/api/kb/candidates`（`server.py:978-1011`）再复用 `CACHE.lookup` 逐条算 `normalize_syn`（同一问题每条 pattern 重算一次，O(n²) 指纹/归一计算）。

### R-06 库名回退逻辑两处
`server.py:712-726`（picked_db 优先 → known dbs 校验 → DEFAULT_DB 回退）与 `orchestrator/main.py:322-331`（allowed_dbs 校验 → default_db 回退），同一规则两处实现；`_with_default_db:393-410` 再在提示词层补一次。

### R-07 关键词/语义表四处重复
`server.py:155-169`（WRITE_PHRASES+READ_MARKERS）、`:175-179`（KB_MARKERS）、`:956-960`（DATA_QUERY_MARKERS）；`qcache.py:93-109`（ENTITIES 15 类）、`:218-225`（_GENERIC 词表）、`:61-80`（_SYNONYMS）；`server.py:142-149`（`_intent_of` 再抄一遍 订单/客户/商品/销售/退款/评价/城市/分类/发货/支付）。同一业务词表维护 4+ 份，加实体要改多处。

### R-08 已废弃的 `saved_query` 仍在 API/表/前端中存活
`KNOWLEDGE_CACHE.md:5-15` 明确"第一版 saved_query 是假的，已重做为 query_pattern"；但 `store.py:68-77`（表）+`:983-999`（增删查）、`server.py:1500-1501,1662-1667,1693-1696`（`/api/saved` GET/POST/DELETE）、`index.html:795,807` 仍完整保留。两套"沉淀"并存，用户/统计分不清哪个是真的。

### R-09 记录导出双份拼装
`transcript.py:222-257`（Markdown）与 `:260-273`（JSONL）各自再拼一遍 schema/event/ts 包装；`_append_jsonl:178-195` 是第三处；三个地方都要维护 `SCHEMA_VERSION` 与字段顺序。

### R-10 `server.py` 内 message+meta 拼装 8 份、audit 9 份、usage 5 份
实测（grep）：`STORE.add_message` 8 个调用点、`add_audit` 9 个、`log_usage` 5 个，每处各自决定 plugin/action/params/intent 口径 → 口径漂移的直接来源（C-07 clarify 漏记就是其中一处）。

---

## 5. 扩展性：最小改动面与"≥3 处"实证

### E-01 新增 1 个 API（如 `GET /api/xxx`）：**最少 3 处，通常 4 处**
| # | 位置 | 改什么 |
|---|---|---|
| 1 | `server.py:1403-1524` do_GET if 链 | 加分支 |
| 2 | `server.py:1393-1400` `_allowed_page` | 若需页面限制，加前缀规则 |
| 3 | `store.py` 业务方法 | 加查询/写入方法（并与具体表 schema 绑定，见 K-03） |
| 4 | `rbac.py:28-33` `ROLE_PAGES` | 若新页面，加角色白名单 |

### E-02 新增 1 个页面：**≥3 处（+前端）**
`index.html` 导航/页面（前端单文件）＋`rbac.py:28-33`（谁能看）＋`server.py:1393-1400`（接口前缀）＋对应 API 路由（E-01）＋若涉写操作还要过 `gate.py`/`ROLE_TASKS`。

### E-03 新增 1 个插件（如 `foo`）：**≥8 处 / 4 个文件 ——"只改 1~2 处"的宣称不成立**
| # | 位置 | 改什么 |
|---|---|---|
| 1 | `rbac.py:10-17` | `ROLE_PLUGINS` 加 `foo` |
| 2 | `rbac.py:20-25` | 若可控写模板，加 `ROLE_TASKS` |
| 3 | `gate.py:44` | 若写插件，加 `WRITE_PLUGINS` |
| 4 | `gate.py:47-50` | 若有免确认 mode，加 `CONFIRM_EXEMPT_MODES` |
| 5 | `server.py:100-132` `_preview_write` | 加 `if plugin == "foo"` 预演分支（现有分支按 e2s/dml 写死） |
| 6 | `server.py:135-149` `_intent_of` | 加意图标签 |
| 7 | `server.py:714,720,732,767` | `("nl2s","dml")` 库参数特判、fallback 条件、库级兜底 |
| 8 | `server.py:1087-1118` `do_confirm` | 加结果渲染分支（现有 e2s/kb/else 三段写死） |
| 9 | `server.py:907` `_harvest_if_good` | 若可采集，加插件判断 |
| 10 | `tests/team/*`、`platform_app/tests/*` | 新增回归 |

实证：`server.py` 中插件名字面量共 **31 行**、`STORE.add_*` 调用点 22 处；`R-07` 词表 4 份。加"数据能力型插件"还要同步 `_known_dbs`/`_dbs_payload`/`DEFAULT_DB` 语义。→ **任何"新增能力只改契约/只改插件目录"的说法都与现状不符。**

### E-04 改 1 个轨迹字段：3 处（R-02）；改 1 个 confirm 状态：3 文件（K-03）
字段/状态这类最基础的结构变更都是"改 3 处以上"，是扩展性的硬约束证据。

---

## 6. P0 / P1 / P2 排序（证据 / 影响 / 修复）

### P0（3 条，必须先修）

| ID | 问题 | 证据（file:line + 实测） | 影响 | 可执行修复 |
|---|---|---|---|---|
| P0-1 | **KB 写能力越权 + 确认闸门被 REST 旁路** | `rbac.py:10-17,28-33`；`server.py:1393-1400,1629-1661,1689-1692`；实测 analyst `GET /api/kb/patterns` 见 boss SQL、`DELETE` 200 删除成功、`POST /api/kb/promote` 200 且 `verified=1` 可被同角色缓存命中（§S-01 H8/H12） | analyst/cs/ops 可写/删/污染知识库；错误 SQL 经缓存直接执行 → 静默错答案；与 `ROLES_AND_DASHBOARD.md:29,33` 直接矛盾 | promote/delete 走 Gate 或独立 `kb_admin`；DELETE 校验 `scope==role` 或仅 boss；`_allowed_page` 拆读/写；补越权回归（3 角色 × 2 接口） |
| P0-2 | **缓存不按 db 隔离 + picked_db 在缓存路径被忽略** | `server.py:246-320,654`；`qcache.py:342-380`；`store.py:1044-1060`；实测 `picked_db=excel_import` 仍执行 `demo_aftersale` SQL（§S-02） | 用户拿到另一个库的数字且无任何报错/提示；错数进审计与统计；违反 `KNOWLEDGE_CACHE.md:168` | `_try_cache(db_hint=picked_db or DEFAULT_DB)`；`lookup()` db 必填硬过滤；补"同问题双库 + 显式选库"回归 |
| P0-3 | **默认演示登录：GET 即签 boss 会话 / Host 不校验 / 反代 loopback 失效** | `server.py:1410-1426,1179-1192,1363`；实测 `Host: attacker.example` 仍 302+Set-Cookie 且 `/api/role`=boss（§S-03） | 浏览器内登录 CSRF；DNS rebinding 跨站读取；同机反代部署时公网免口令拿 boss（写权限+全页面） | `/quick` 改 POST+Origin+一次性 nonce；Host 白名单；loopback 判定识别反代并默认拒绝；生产默认 `PLATFORM_DEMO_LOGIN=0` |

### P1（6 条）

| ID | 问题 | 证据 | 影响 | 修复 |
|---|---|---|---|---|
| P1-1 | 审计不可归因（audit 4 列恒空） | `store.py:222-233,627`；真实库 332/332 全空（§S-05） | 事故无法追责、登录爆破无法关联账号、审计合规不达标 | `add_audit(user=...)` 必写 uid/dept/role/error_code；补断言 |
| P1-2 | 跨用户/跨角色读（audit/stats/kb patterns） | `server.py:1478-1497,1502-1521`；`store.py:657,938-971,1164`；实测 ops 读 boss 审计、analyst 读 boss SQL（§S-06 H7/H8） | 问题原文/SQL/登录记录跨角色泄露 | 读接口加 viewer 过滤；`/api/kb/harvest` 归 `monitor`（boss） |
| P1-3 | Gate 僵尸 EXECUTING + 状态落库晚于业务写 | `gate.py:136-156`；`store.py:688-711,752-774`；`server.py:1070-1140`；实测重启后永久"正在执行中"（§C-03） | 崩溃后既不能重试也无法确定是否写入；7 天后静默消失 | EXECUTING 超时回收/UNKNOWN 状态；`finish` 提前或 `try/finally`；管理端强制收口 |
| P1-4 | 会话吊销缺失（登出/改密不失效旧 token） | `server.py:1576-1583,1236-1262`；`store.py:849-859,887-891`；实测 token2/改密后旧 token 仍 200（§S-08 H5/H6） | 劫持后无法踢下线；改密=永久接管 | 改密/重置后按 user 删会话；提供"吊销全部"；改密要求旧口令 |
| P1-5 | 账号锁定 DoS（uid 泄露 + 按 uid 计数） | `server.py:1437-1440,1542-1566`；`auth.py:184-241`（§S-07） | 5 请求/5 分钟可锁死 boss，反复可长期锁 | IP 强锁 + 账号仅延迟/验证码；登录页不暴露 uid；锁定外置 |
| P1-6 | 统计口径竞争 + clarify 漏记 usage | `server.py:508-545`；`store.py:531,907,1142`；实测 `{messages+1,audit+1,usage0}`、`turn_trace 21 vs usage 222`（§C-07） | 看板"21 轮/222 调用"、缓存加速比双口径，SLA/成本决策失真 | 统一 turn_trace 为事实源；clarify 补 log_usage；CLI 加口径自检 |

### P2（9 条）

| ID | 问题 | 证据 | 影响 | 修复 |
|---|---|---|---|---|
| P2-1 | 单轮 7 次写事务 + 读路径写 last_seen | `server.py:1596-1628`；`store.py:452,615,894,487,861-885`；实测 7 tx（§C-05） | 高并发下写排队放大延迟；崩溃产生部分记录 | 单事务聚合；审计/usage 异步批量；last_seen 节流 |
| P2-2 | 进程内状态不可跨实例（CLARIFY/限流/FALLBACK/熔断） | `server.py:415-505,74-86`；`auth.py:184`；`docs/并发问题报告.md:130-154` | 多实例行为不一致/限流翻倍/熔断连坐 | 外置 Redis 或启动文件锁拒绝多实例 |
| P2-3 | `_migrate_unique_scope` 失败静默降级非唯一索引 | `store.py:249-281`；实测 4 进程未触发但路径存在（§C-08） | 唯一约束丢失→重复沉淀 | 失败拒绝启动/写入，不静默降级 |
| P2-4 | 历史会话 owner NULL（62/124） | `server.py:1385-1390,1031-1045`；只读实测（§C-09） | 用户看不到自己旧会话；旧 pending 只有 boss 能处理 | 回填/归档并明示 |
| P2-5 | 错误/日志泄漏（异常文本回显、query 入日志、params 明文 SQL） | `server.py:703-706,1141-1146,1199-1200`；`store.py:627`（§S-09） | 内部信息外泄、用户问题进运维日志 | 统一 err_id；日志只记 path；lookup q 打码 |
| P2-6 | 未登录 `/api/health`、`/api/users` 暴露面 | `server.py:1427-1440`（§S-10） | 组织名单/插件问题/熔断开状态泄露（并被 P1-5 利用） | 拆公开探活与运维详情；登录页只给角色标签 |
| P2-7 | Cookie 默认无 Secure、无安全响应头 | `auth.py:166-176`；实测 Set-Cookie 无 Secure（§S-11） | 明文传输/MIME 嗅探 | 默认 Secure；补 nosniff/Referrer-Policy |
| P2-8 | 冗余：5 张日志表 / trace schema 3 份 / gate 2 套 / data_version 2 份 / saved_query 残留 | 见 §4 R-01~R-10（file:line 已列） | 字段/口径每改必漏一处；维护成本高 | 单事实源 + 派生视图；删 `saved_query` 与内存版 Gate |
| P2-9 | 文档与实现漂移（见 §8） | 见 §8 | QA/运维按旧文档验收会误判；新人理解错权限模型 | 同步 README/KNOWLEDGE_CACHE/ROLES/并发问题报告 |

---

## 7. 正向验证（确认"已守住"或"本轮未发现"）

| # | 项 | 实测 |
|---|---|---|
| G-01 | 身份只取服务端会话，body `user_id` 无效 | cs cookie + `body.user_id=u_boss` 请求写操作 → `denied=True, reason=no_write_permission`（H10） |
| G-02 | 会话 IDOR 防护 | cs 读/导出/删除 boss 会话 → 全部 403；`/api/sessions` 列表只含自己（H11） |
| G-03 | 待确认项归属 | cs/ops 点 boss 的 confirm → `denied`；cs 查 boss `/api/pending` → `[]`；boss 确认成功且 dispatch 1 次（H9） |
| G-04 | 路径穿越 | `/api/sessions/..%2f..%2fetc%2fpasswd` → 403；导出文件名为 `_safe_sid` 白名单（transcript.py:62-63） |
| G-05 | SQL 注入 | store 全参数化；`picked_db` 先过 catalog 白名单，恶意库名被洗成 None 且不进入 SQL（H14） |
| G-06 | 请求体护栏 | 非法 `Content-Length`→400、非 JSON→400、3MB→413（H13）；非法 `days=abc`→500 但只回 `err_id` 不泄栈 |
| G-07 | Gate 幂等/持久化（单+多进程） | 16 线程执行 1 次；2 进程 claim 1 成功；重启后 pending 仍在（C-01/02） |
| G-08 | 并发迁移 | 4 进程 × 4 轮同时启动老库，`uq_qp` 保持 `UNIQUE(...,scope)`，无降级（C-04） |
| G-09 | SQLite 锁 | 32 线程 3840 写 0 错；3 进程 900 写 0 `database is locked`（C-04） |
| G-10 | 缓存 data_version/scope 隔离（显式 db 时） | `qcache.lookup(db=..., scope=...)` 版本/角色不符不命中（既有 `selftest_cache_version.py` + 本审查 harvest/lookup 行为一致） |
| G-11 | 缓存时间隔离 | 实测 6 组同义时间问法 `normalize_syn` 均不同（上个月≠这个月、去年≠今年、昨天≠今天、本周≠上周、最近一周≠最近一个月、2026年1月≠2月）——`_residual` 把时间字面量当"具体值"抽走，**当前无跨时间误命中**（但依赖字面量残片，属脆弱实现，见 R-07） |
| G-12 | CSRF 正常分支 | `Origin/Referer=http://evil.example` → 403；`SameSite=Strict` + `HttpOnly` 已生效（H3/H4） |
| G-13 | LLM 故障降级/500 不泄栈 | `server.py:680-702` 熔断/网络错误给人话；`_internal_error` 只回 err_id（H13） |

---

## 8. 文档漂移（对照 `platform_app/*.md`、`docs/并发问题报告.md`）

| 文档 | 行 | 文档说法 | 实际代码 | 严重度 |
|---|---|---|---|---|
| `platform_app/README.md` | 151 | "待确认队列在内存，重启丢失；多实例要换 Redis" | `gate.py:22-38` + `store.py:194-211,668-774` 已落 `confirm_task`，重启不丢（C-02 实测） | P2（误导验收） |
| `docs/并发问题报告.md` | 32,156-185 | "Gate 普通 dict 无锁、进程内存、重启丢失" | 同上，报告日期 2026-11-19，早于落库改造（2026-11-21） | P2 |
| `platform_app/KNOWLEDGE_CACHE.md` | 27,61,160 | "第 3 层模糊匹配（编辑距离≥0.82）"；实测汇总含 fuzzy | `qcache.py:17-39` 已**删除**模糊匹配（"误命中 5/10，宁可漏不可错"）；`lookup` 只有 exact/syn（`qcache.py:366-380`） | P2 |
| `platform_app/KNOWLEDGE_CACHE.md` | 168 | "跨库不共享，按 db 隔离，`question_norm+db` 唯一" | 唯一索引确为 `(norm,db,scope)`，但 `lookup(db=None)` 不过滤 db → **S-02 跨库串数据** | **P0 相关** |
| `platform_app/ROLES_AND_DASHBOARD.md` | 29,33 | analyst 可做写操作无；kb 导入必须过确认闸门 | analyst 可 promote/delete 知识库（S-01） | **P0 相关** |
| `platform_app/ROLES_AND_DASHBOARD.md` | 44-51 | 四层权限拦截 | 漏了"页面前缀即接口权限"这一层；kb REST 写接口完全不在 4 层里 | P1 相关 |
| `platform_app/ROLES_AND_DASHBOARD.md` | 136,148 | `/api/role?user=<id>`；"无登录，前端切身份" | 实际 `/api/role` 忽略 user 参数（`server.py:1482-1485`）；已实现服务端会话鉴权（README/`auth.py`） | P2 |
| `platform_app/HARVEST_MONITOR.md` | 101 | 采集监控页"老板专享" | `/api/kb/harvest` 前缀映射 `kb` 页面，analyst 也可访问（S-06） | P2 |
| `platform_app/README.md` | 62 | "全部留痕：每次决策、执行、确认、取消都写 audit" | 确实写 audit，但 audit 不含操作人（S-05）；且 clarify 分支不写 usage（C-07） | P1 相关 |
| `platform_app/README.md` | 127-133 | 数据存储只列 `sessions/messages/audit` | 实际 12 张表（`store.py:9-212`），含 `query_pattern/web_session/turn_trace/confirm_task` 等未文档化 | P2 |

---

## 9. 纪律声明

**只读审查，未改动任何源码/真实库。**

- 源码：仅 `read/grep`，未编辑 `platform_app/`、`plugins/`、`orchestrator/` 下任何文件；`git status --porcelain` 仅 `?? results/audit/`（本报告所在未跟踪目录）。
- 真实数据库：`data/platform/platform.db` 仅以 `sqlite3 ... ?mode=ro` 只读打开做统计；所有并发/幂等/HTTP 实测均在 `%TEMP%` 下用 `sqlite backup` 复制的副本上执行，夹具前后未写真实库。
- 环境：未启动 `platform_app.server`（8800 留给 QA）；HTTP 夹具仅在进程内绑定 `127.0.0.1:8877` 且跑完 `shutdown()`；未读取/输出 `.env` 任何值；未调用真实 LLM（最终复跑 `orch.handle` 调用 0 次；早期一版夹具误触一次已在元信息如实披露）。
- 临时脚本：仅存在于 `C:\Users\Lenovo\AppData\Local\Temp\dsh-eBeZnu\`（`audit_db_*.py`、`audit_s1_core.py`、`audit_s2_http.py`、`audit_s3_multi.py` 及对应 `audit_*` 临时库目录），未写入仓库。
- 本报告是本次审查唯一写入仓库的文件：`results/audit/20261121/02-platform-backend.md`。
