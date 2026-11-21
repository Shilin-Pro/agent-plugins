# 05 · QA 黑盒验收报告（含修复后复测）

| 项 | 内容 |
|---|---|
| 任务 | task-5（QA 实测产品当前可用性与缺陷挖掘） |
| 执行 | qa-verifier（审查阶段）+ lead（修复后复测与报告收口） |
| 时间 | 2026-11-21（Asia/Shanghai） |
| 代码基线 | `agent-plugins` HEAD `f130d2f` + 2026-11-21 修复（工作区未提交） |
| 被测服务 | `platform_app.server`（127.0.0.1:8812，隔离临时库）；MySQL 127.0.0.1:3306；真实 LLM（少量） |
| 证据 | `results/audit/20261121/qa-artifacts/`（100 条用例 JSON、响应体、服务日志、导出文件） |

## 1. 测试矩阵与结果（修复前基线）

原始 100 条黑盒用例（A 登录/鉴权、B 读问答、C 写确认、D 边界、E CLI、F 前端、G 演示开关）：

| 阶段 | 覆盖 | 结果 |
|---|---|---|
| A 登录/鉴权/权限 | 未登录 401、错误口令、锁定、越权、CSRF、伪造 user_id、会话 IDOR | 26/26 通过 |
| B 读路径 E2E | 指标快路径、LLM 路径、跨库歧义、超长输入、伪会话 | 7/9（2 缺陷） |
| C 写确认链路 | 预演→确认→审计→重复确认幂等→取消→乐观锁 | 16/16 通过 |
| D 边界与异常 | 空消息、坏 JSON、413、非法库、删会话、写越权、导出 | 16/19（3 缺陷） |
| E 插件 CLI 契约 | describe/run/--stdin/坏 JSON/缺参/未知命令/注入文本/预演 | 18/18 通过 |
| F 前端静态 | 页面 200、接口调用、脚本语法、XSS 面、demo 开关 | 7/8（1 缺陷） |
| G 演示登录开关 | 关闭后 demo 403/quick 不签发、口令登录不受影响 | 4/4 通过 |

**修复前合计：100 条 / 通过 94 / 失败 6。**

### 6 条失败项（均为真实缺陷，已修）

| ID | 缺陷 | 修复 | 复测 |
|---|---|---|---|
| B5c | 用户显式选库 `demo_aftersale` 后仍弹跨库歧义 | `_try_metric` 按 `picked_db` 过滤候选 | ✅ 200 / path=metric / db=demo_aftersale，无 clarify |
| B7 | 不存在的 `session_id` 被接受，写入 2 条孤儿消息 | `/api/chat` 先查会话存在性，不存在 404 | ✅ 404 `session_not_found`，消息 0 条 |
| D5 | 句子里带库名时指标路径不命中，落到缓存返回另一口径（20 vs 16 行） | 平台从文本提取真实库名提为 picked_db；指标匹配前清洗库名片段 | ✅ path=metric / db=excel_import / 16 行 |
| D7 | 删除不存在的会话静默 `ok=true` | 先查存在性，404 | ✅ 404 |
| D8 | analyst 说「加个备注」漏判写意图，交给 LLM 兜底（多花 2.2s 且回答不精确） | 写意图词表补「加个备注/加条备注」；确定性拒绝 | ✅ denied=true / reason=no_write_permission / 0 LLM |
| F02b | 确认卡片只存在对话流里，刷新后丢失（后端已落库但前端不恢复） | `openSession` 后调 `/api/pending?session_id=` 重建卡片 | ✅ 后端 pending=1；前端 JS 语法通过 |

## 2. 修复后复测（lead 执行）

在隔离临时库 + 禁止 LLM 的夹具下复测上述路径（`%TEMP%\qa_retest*_20261121.py`，不留在仓库）：

```
PASS B7-bogus-session-404      404 session_not_found=True
PASS D5-db-in-text-metric      200 path=metric db=excel_import rows=16
PASS B5c-picked-db-no-clarify  200 clarify=False path=metric db=demo_aftersale
PASS D7-delete-missing-404     404
PASS D8-analyst-write-denied   200 denied=True reason=no_write_permission llm=[]
PASS F02b-pending-restore      pending=1（含 preview.would_affect=1）
PASS S05-audit-attributed      audit 行 user_id 已写入（修复前 332 行全空）
PASS S03-demo-cross-site-403   Origin 跨站 403
复测 8 项，失败 0
```

另外修复后全量回归：`run_all_tests.py --db` **38/38 套件通过**（见 `results/test_report_20261121_final.json`）。

修复后线上冒烟（真实 `platform_app.server` + 真实 MySQL，`platform.db` 先备份后恢复）：

```
PASS health / demo_login / create_session
PASS chat_metric_0llm         path=metric rows=16（0 LLM）
PASS cross_db_clarify_avoided 显式选库不弹歧义
PASS bogus_session_404
```

> LLM 路径修复后未能真实复跑：供应商账户余额不足（HTTP 402）。已实测该失败形态
> 有降级话术（CLI/平台都不崩），LLM 功能正确性证据来自修复前 QA 实测。

## 3. 修复前发现但未列入 6 条失败的观察（已处理/记录）

| 项 | 观察 | 处理 |
|---|---|---|
| 超长消息 | 16209 字输入 → 1 万 token prompt（成本放大 10 倍） | 已加 `MAX_TEXT_CHARS=4000`，超限 400 |
| 登录锁定 DoS | 未登录可枚举 uid，连错 5 次锁死他人账号 | 锁定 key 改为「账号+来源 IP」 |
| 改密不踢旧会话 | 同账号另一 token 改密后仍有效 | 改密撤销该账号全部会话 |
| 审计不可归因 | audit 332 行 user_id/dept/role 全空 | `add_audit(user=...)` 补齐 14 处调用点 |
| 知识库写越权 | analyst 可 promote(verified=1)/删 boss 沉淀 | 写权限收口 boss/ops + 归属校验 |
| 缓存跨库 | 显式选库在缓存路径被忽略 | cache 按 picked_db 硬过滤（已加回归） |
| 演示登录 | GET /quick 无 Host 校验，rebinding/反代下可拿 boss | Host 白名单 + 反代头 + 跨站头 + Origin 校验 |
| 前端 XSS 边角 | `esc()` 不转义单引号 | 已补 `'` |
| 前端 pending 恢复 | 见 F02b | 已修 |
| 导出/会话轨迹 | md/jsonl/traces 均正常 | 无需修 |

## 4. 未覆盖/无法测试项（如实说明）

- **真实客户问法准确率**：200 题是自建回归集，不等于客户验收集；本轮未做客户语料评测。
- **多实例部署**：未搭多进程/反代环境；`CLARIFY`/登录限速/熔断仍是进程内状态。
- **高并发压测**：仅 32 线程/3840 次写级别（另见平台审查报告），未做万级 QPS。
- **浏览器真机渲染**：只做静态 JS 语法 + 接口一致性检查，未跑 E2E 浏览器。
- **LLM 全量组**：修复后未重跑 `--all`（避免重复费用）；修复前已实测 5 条读 + 1 条写确认链路。

## 5. 产品可用性结论

**可用于演示与小范围内网试用的路径**（均已实测）：

- 登录（口令 + 本机演示快捷登录/关闭开关）、角色权限、会话管理；
- 指标快路径（零 LLM，毫秒级）+ 跨库歧义澄清 + 选库；
- 自由 NL2SQL（LLM，10~20s）、SQL 安全 guard、结果直渲染；
- 写确认链路：预演 → 人工确认 → 乐观锁 → 审计 → 幂等/取消；
- 知识库文档问答、缓存沉淀、会话导出、运营看板；
- 4 个插件 CLI 契约（describe/run/退出码/错误信封）。

**交付前必须执行的部署动作**（见 00-验收报告 §5）：`PLATFORM_DEMO_LOGIN=0`、只读 DB 账号、
强口令、HTTPS/反代、备份 `data/platform/platform.db`。

## 6. 声明

审查阶段未改源码（仅写报告与证据文件）；修复由 lead/各修复任务完成并已跑回归；
临时夹具与数据库副本均在 `%TEMP%` 并已清理，`data/platform/platform.db` 未被测试污染。
