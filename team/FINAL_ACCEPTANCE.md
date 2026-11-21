# 最终验收（2026-11-19 晚 · 框架升级 + LLM 切换后）

> 对象：`agent-plugins/`（平台 / nl2s / FAQ / KB / 网关 / stock-flow）
> 环境：Windows + Python 3.11（`excel2mysql/.venv`）+ 真实 MySQL + 本机 Ollama
> 结论：**可运行、可回归、可扩展；31/31 套件、真实 HTTP 21/21、网关 20/20、库存 11/11；会话记录 6/6、缓存质量 6/6。**

## 1. 模型切换

| 项 | 值 |
|---|---|
| 模型 | `deepseek-ai/DeepSeek-V4.1-Flash`（SiliconFlow `/models` 返回的准确 ID） |
| 思考开关 | `LLM_ENABLE_THINKING=0` |
| 超时 | `LLM_TIMEOUT=120`；nl2s 单次 SQL 生成 `LLM_TIMEOUT_S=90` |
| 生效位置 | `excel2mysql/.env`、`orchestrator/llm.py` 默认值、`plugins/nl2s/db.py` 回退、`excel2mysql.py` 默认值 |
| 测试结果 | 12 题 nl2s 评测：执行 12/12、口径 12/12，生成平均 1.83s、最大 5.10s |

**为什么关思考**：V4.1 Flash 开启思考时，同一个约 2000 字 SQL prompt 会长时间不返回
（实测 >5 分钟）；关闭后分类题 1.3~2.8s、12 题评测 17~23s。需要推理能力时设
`LLM_ENABLE_THINKING=1`，但要接受延迟与超时风险。

## 2. 验收矩阵（全部真实执行）

| 层 | 结果 | 证据 |
|---|---|---|
| 全量套件 | **31/31 通过**（19 offline + 8 db + 2 llm） | `results/full_acceptance_cache_quality.json` |
| nl2s 12 题 | 执行 12/12，口径 12/12 | `plugins/nl2s/tests/eval_result.json` |
| 网关 20 项 | **20/20** | `api-gateway/sdk/test_e2e.py` |
| 平台真实 HTTP | **21/21** | 见第 3 节 |
| stock-flow | **11/11** | `stock-flow/src/test_flow.py` |
| e2s | inspect 3 行/3 列；import 3 行（临时表已 DROP、catalog 已恢复） | 本轮实测 |
| kb | 真实 Ollama 导入 1 文档/1 分块；检索命中 `kb:1:1` | 本轮实测 |
| 会话记录 | **6/6**；真实 2 轮写入 `turn_trace`；MD/JSONL 导出、JSONL 落盘均通过 | 本轮实测 |
| 缓存质量 | **6/6**；坏模式 #29 已失效，销量题缺事实表/NOW 基准禁止沉淀 | 本轮实测 |

## 3. 平台真实 HTTP 21 项

- `health` / `users`（仅 id+name）/ `login` / `role`（kb 在插件清单）
- `dbs`：`['demo_aftersale','excel_import']`，默认 `excel_import`
- `session` → 多轮对话
- 指标：本月销售额（metric，带 `sql`/`sql_source=metric`）
- 系列：每个城市订单数（16 行）
- 多轮 LLM：2026 年 4 月订单 3 单（库名幻觉已回退）
- 分类：一级分类 6 行（手机数码 38，含验收测试商品）
- 知识库：住宿标准问答 `kb_direct=true`，带引用
- 统计/知识库/审计/待确认接口 200
- 写操作：`dml` 进入待确认 → 取消成功，数据库未改

## 4. 本轮修复（框架升级 + 模型切换暴露）

| ID | 级别 | 问题 | 修复 |
|---|---|---|---|
| BUG-011 | P0 | 缓存未命中 `return None` → 所有 LLM 查询/写意图 500 | 继续走 LLM |
| BUG-012 | P1 | LLM 空库名/臆造 `order_db` 在插件执行前未纠正 | `allowed_dbs + default_db` 传入 orchestrator，执行前回退 |
| BUG-013 | P1 | history 含当前句，禁用规则路由，多轮查询变“缺库” | 去掉当前句；仅追问传 history |
| BUG-014 | P1 | 时间/数值/GROUP BY 合法结果被空结果修复清空 | `suspicious_total` 加 GROUP BY 规则 + 补噪音/比较词 |
| BUG-015 | P0 | “2026年2月”命中“1月”缓存返回错数 | 时间值进入缓存特征 |
| BUG-016 | P1 | FAQ 关键词阈值过低，分类题被无关条款挤掉 product 表 | 0.15→0.50 |
| BUG-017 | P1 | prompt 占位符 `db` 被照抄；guard 不认 `WITH RECURSIVE` | 真实库名替换 + CTE 正则支持 RECURSIVE |
| BUG-018 | P2 | 语义测试依赖 Ollama RAG，CI 可能挂起 | 测试内 `NL2S_FAQ_RAG=0` |

## 5. 可扩展性检查

1. **插件**：`orchestrator.registry.discover()` 自动发现 manifest；新增插件只需
   `plugins/<name>/manifest.json + cli.py`，平台会出现在 health/工具清单。
2. **新库**：`data/catalog/<db>/` + `data/semantics/<db>.json`；`semantics_lint` 对账，
   `dbs` 端点自动列出并标注 `configured`。
3. **FAQ/口径**：`data/faq/<db>/*.md`，`faq_import` 生成草稿；`NL2S_FAQ=0` 可整体回滚，
   `NL2S_FAQ_RAG=0` 可只保留精确层。
4. **测试**：`run_all_tests.py` 按 offline/db/llm 分组；新增套件加一行即可；
   团队验收在 `tests/team/`，全部先红后绿。
5. **配置回滚**：`LLM_MODEL` / `LLM_ENABLE_THINKING` / `NL2S_FAQ*` 都是环境变量，
   换模型/关新特性不需要改代码。

## 6. 复现命令

```powershell
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
Set-Location "E:\dify实战\agent-plugins"
$env:LLM_TIMEOUT = "90"

& $PY run_all_tests.py --all          # 31 套件（含真实 LLM）
& $PY -m plugins.nl2s.tests.eval_e2e  # 12 题口径
& $PY -m tests.team.test_platform_smoke
```

## 7. 残余风险

1. V4.1 Flash 开启思考时延迟不可控；生产保持 `LLM_ENABLE_THINKING=0`。
2. FAQ 关键词兜底仍是启发式；新增 FAQ 条目后建议跑 `selftest_faq` 与 12 题评测。
3. `LLM_MAX_TOKENS=4000` 未下调；若成本敏感可单独限制 SQL 生成。
4. 网关每个 API Key 请求仍新建 `web_session`（BUG-010，未修）。
5. 测试会在平台库/库存库留下 `TEAM-*` 验收数据；已尽量使用临时库/临时表。
6. 缓存准入是启发式（看事实表/时间过滤/MAX 锚点）；新增业务问法后建议补
   `test_cache_quality`，宁可漏缓存也不缓存错数。

## 8. 前端与登录（2026-11-19 晚，第三轮）

- **前端重做**：`platform_app/index.html` 全量重写为浅色两栏布局，
  含会话搜索/删除、库选择器、Markdown 渲染、SQL 折叠、写操作确认卡、
  toast、打字动画、快捷示例、移动端抽屉；截图见
  `results/ui_login.png`、`results/ui_chat.png`、`results/ui_mobile.png`。
- **登录简化**：
  - 快捷进入：本机点「老板/分析/客服/运营」直接登录（`PLATFORM_DEMO_LOGIN=0` 可关）；
  - 口令登录仍保留；登录后侧栏 🔑 可自助设置 ≥6 位口令（不用改 .env、不用跑 CLI）；
  - 书签式入口 `/quick?role=boss`。
- 回归：`tests/team/test_login_simple.py` 10 条；前端结构经 `node --check` +
  headless Edge DOM/截图校验；全量 **31/31**。
