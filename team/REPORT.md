# 交付报告：agent-plugins 缺陷修复（Agent 团队执行）

> 日期：2026-11-19
> 工作区：`E:\dify实战`　主线：`agent-plugins/`
> 环境：Windows + Python 3.11（`excel2mysql/.venv`）+ 真实 MySQL + 本机 Ollama（bge-m3）

## 0. 结论

**主线的阻断性缺陷已修复，项目恢复到可启动、可登录、可问答、可回归的状态。**

- **P0 × 3**：源码语法损坏（服务起不来）、知识库问答必 500、四个账号全部无法登录。
- **P1 × 4**：kb 权限未注册/直通绕过、网关公开登录被拦、CORS 凭证模式失效、
  畸形事件 503 引发无限重投。
- **P2 × 2**：重放后死信不消失、kb 导入确认文案错误（均已修）；
  另有 1 条 P2（网关每请求建会话）记录不修。
- **新增 19 条真实场景验收用例**，修复前 10 失败 + 2 错误，修复后 **19/19 通过**。
- **全量回归 20/20 套件通过**（原 15 + 新 5），`run_all_tests.py --db` 无失败。
- **真实 HTTP 复核**：平台 KB 问答 200 且带引用；网关免鉴权登录 200、CORS 回显、
  受保护接口仍 401；Web 经网关登录后可正常拿到 boss 身份。

## 1. 团队与分工

| 角色 | 职责 | 本轮产出 |
|---|---|---|
| A0 编排/验收 | 划范围、排优先级、集成、最终验收 | 本报告、门禁结论 |
| A1 缺陷猎人 | 复现、定级、根因 | `team/BUGS.md`（含证据与已排除假设） |
| A2 修复工程师 | 最小修复、目标用例、风险说明 | `team/FIXES.md`、代码 diff |
| A3 独立测试 | 从 README/契约写全新用例，先红后绿 | `tests/team/` 5 个模块 19 条 |
| A4 回归/安全 | 全量回归、权限边界、抗过拟合审查 | 回归报告、残余风险 |

执行约束：**修复者不改验收测试，测试者不改生产代码**；P0 阻断允许 A0 先行热修并留痕
（BUG-001 即此情况）。角色协议见 `team/ROLES.md`。

## 2. 范围与边界

- 纳入：`platform_app/`、`orchestrator/`、`plugins/`、`api-gateway/`、`stock-flow/`、
  `data/platform/platform.db` 的配置一致性。
- 不纳入：`excel2mysql/`（底座只读引用）、`ChatBI-Dify/`（独立实验台）、`_kb_work/`（归档）。
- 未跑 `--all`（真实云端 LLM 端到端）：有费用且非确定性，本轮以离线+真实 DB+真实 HTTP 为准。

## 3. 缺陷与修复

详见 `team/BUGS.md` 与 `team/FIXES.md`。一句话版：

| ID | 级别 | 用户可感知问题 | 修复 |
|---|---|---|---|
| BUG-001 | P0 | 平台起不来（语法错误） | 还原被写坏的 cache→KB 分支 |
| BUG-002 | P0 | 问制度文档必 500 | `log_usage` 传 user dict |
| BUG-003 | P1 | kb 不在权限清单/直通绕过 | 四角色注册 kb + 直通校验 |
| BUG-004 | P1 | Web 经网关登录必 401 | 公开路径白名单 |
| BUG-005 | P1 | 浏览器凭证模式被 CORS 拦 | 回显 Origin + Vary |
| BUG-006 | P1 | 坏事件 503，事件源无限重投 | 400 `bad_request` |
| BUG-007 | P2 | 重放成功后死信还在 | 更新台账 |
| BUG-008 | P2 | 确认卡片「影响 None 行」 | kb 专属文案 |
| BUG-009 | P0 | 四账号全部登录失败 | 重置口令 + 启动自检告警 |
| BUG-010 | P2 | 每请求新建 web_session | 记录，另开设计 |

## 4. 测试方法：如何保证「新案例、不过拟合」

1. **用例来源是外部契约**：README、`openapi.json`、插件 manifest、用户故事；
   A3 写用例时不看 A2 的修复 diff。
2. **先红后绿**：修复前逐条运行并留存失败断言（`results/team_red_before_fix.md`），
   修复后才允许绿；没有「改断言迁就实现」。
3. **黑盒优先**：平台走真实 HTTP（登录→建会话→聊天→查审计/用量）；网关走真实
   HTTP + 假后端；库存走真实 MySQL + HTTP；只对稳定公开函数做少量白盒。
4. **数据隔离**：平台/KB 用临时 SQLite，库存用唯一 `TEAM-*` event_id；
   不依赖历史脏数据，可重复执行。
5. **每题带反例**：坏报文/未知类型/错误 qty、无权限角色、KB 空库、
   未登录访问、白名单外 Origin、重放后死信。
6. **抗过拟合复审**：CORS 单独补了一条不依赖登录的算法单测；权限用临时收紧角色
   （不是只测默认配置）；库存用「先失败→改状态→重放成功」的真实修复流程。

**局限（不夸大）**：19 条是验收样例，不是全量形式化证明；LLM 真实链路的
非确定性未在本轮覆盖；原有 200 题指标评测仍是自建回归集。

## 5. 红 → 绿证据

- 红测摘要：`results/team_red_before_fix.md`
- 绿测原始输出：`results/team_green_after_fix.txt`（5 模块，19 条，0 失败）
- 全量回归：`results/team_regression_final.json`（20/20）

关键数字：

| 阶段 | 结果 |
|---|---|
| 修复前新用例 | 10 failures + 2 errors |
| 修复后新用例 | 19/19 OK |
| 原有 15 套件 | 15/15 OK（未回归） |
| 全量 20 套件 | 20/20 OK |

## 6. 真实服务复核

平台（临时 :8899，修复后重启）：

```
GET  /api/health -> 200, plugins=[dml,e2s,kb,nl2s]
POST /api/login  -> 200 (boss)
GET  /api/role   -> 200, plugins=[e2s,nl2s,dml,kb]
POST /api/chat   -> 200, kb_direct=True, refs=[kb:3:4, ...]
```

网关（临时 :8901，假后端/真平台）：

```
POST /api/v1/platform/api/login (匿名) -> 200 + Set-Cookie
GET  /api/v1/platform/api/role  (匿名) -> 401
GET  /api/v1/platform/api/users (Origin) -> 200, ACAO=Origin, ACAC=true, Vary=Origin
Web 登录 -> 带 Cookie 调 /role -> 200, role=boss
```

库存事件（真实 MySQL）：

```
缺字段/未知类型/qty=abc -> 400 bad_request（修复前 503）
未入仓售出 -> 409 -> 入仓 -> /replay 200 -> 死信消失
```

## 7. 运维动作与当前状态

1. 已执行 `python -m platform_app.server --reset-passwords`，4 个账号与 `.env` 的
   `PLATFORM_DEFAULT_PASSWORD` 一致（不在此报告写明文）。启动日志不再出现口令失配告警。
2. 修复后临时启动的 :8899（平台）与 :8901（网关）**已停止**；未占用正式端口。
3. 测试数据：平台库新增了 boss 的验收会话/消息/审计/用量；库存库新增 `TEAM-*`
   事件与商品行。均为可识别的测试数据，未执行删除（避免误删业务数据）。
4. 需要恢复正式服务时：`python -m platform_app.server`（默认 8800）、
   `python api-gateway/gateway.py`（默认 8900）。

## 8. 残余风险

1. **BUG-010**：网关每个 API Key 请求新建 `web_session`，流量大时表膨胀；
   需要「按 uid 复用 + 撤销」的设计，不适合塞进本轮修复。
2. **kb 预演信息量**：确认卡片对 kb 显示 `dry_run/cmd`，不是文件/分块预览；
   建议给 kb 加只读 `preview` 模式（本轮未做）。
3. **dml/e2s 预演**：`_preview_write` 固定走子进程，`dry_run` 被分发层短路，
   dml「预演影响行数」实际未执行——既有行为，本轮未改。
4. **LLM 真实链路**：`--all` 未跑；决策波动、云端 5xx、真实问法准确率需另做验收。
5. **同 host 不同 port 被视为同源**：`_cross_site` 只比 host（既有取舍），
   本轮未改；上生产域名时应收紧到完整 origin。
6. ~~文档口令历史~~：已在本轮修正——`platform_app/README.md` 与根 `README.md`
   不再写「demo1234」，改为「env/.env → 首次随机生成」+ `--reset-passwords`。

## 9. 复现命令

```powershell
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
Set-Location "E:\dify实战\agent-plugins"

# 单条验收（红/绿都可用同一命令）
& $PY -m tests.team.test_platform_smoke
& $PY -m tests.team.test_kb_rbac
& $PY -m tests.team.test_kb_confirm
& $PY -m tests.team.test_gateway_contract
& $PY -m tests.team.test_stock_flow_api

# 全量（offline + db）
& $PY run_all_tests.py --db
```

## 10. 交付物

- 团队协议：`team/ROLES.md`
- 缺陷台账：`team/BUGS.md`
- 修复记录：`team/FIXES.md`
- 验收用例：`tests/team/`（7 模块 37 条）
- 证据：`results/team_red_before_fix.md`、`results/team_green_after_fix.txt`、
  `results/team_regression_final.json`
- 本报告：`team/REPORT.md`


---

## 11. 第三轮：框架升级 + LLM 切换（2026-11-19 晚）

- 模型切到 `deepseek-ai/DeepSeek-V4.1-Flash`，`LLM_ENABLE_THINKING=0`；
  详细验收见 `team/FINAL_ACCEPTANCE.md`。
- 全量 **31/31 套件**（含真实 LLM）；平台真实 HTTP **21/21**；网关 **20/20**；库存 **11/11**；会话记录 **6/6**、缓存质量 **6/6**。
- 新增修复 BUG-011~018：缓存 miss 返回 None、LLM 库名幻觉（执行前回退）、
  多轮 history 路由、空结果修复误清空、缓存跨月、FAQ 误注入、CTE/库名占位符。
- 扩展点：插件 manifest 自动发现、catalog/semantics 新库、FAQ 精确/RAG 开关、
  `run_all_tests` 分组、`LLM_*` 环境变量回滚。
