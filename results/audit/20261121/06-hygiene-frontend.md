# 06 · 前端 / 文档 / 仓库卫生 / 双路线冗余 审查报告

| 项 | 内容 |
|---|---|
| 任务 | 共享任务 task-6（前端、文档、仓库卫生、双路线冗余） |
| 审查人 | hygiene-frontend（受严格验收经理 lead 指派） |
| 时间 | 2026-11-21（Asia/Shanghai） |
| 代码基线 | `E:\dify实战\agent-plugins` 工作区，HEAD `f130d2f`（2026-11-21 12:38），`git status` 仅 `?? results/audit/` |
| 审查方式 | **只读源码 + 静态计数 + 只读命令实测**；未启动平台/网关/库存服务（8800 留给 QA）；未全量重跑测试（引用 11-19 既有报告与源码静态计数）；未删除/移动/改名任何仓库文件 |
| 环境 | `E:\dify实战\excel2mysql\.venv\Scripts\python.exe`，`PYTHONIOENCODING=utf-8` |
| 密钥纪律 | 未读取、未输出任何 `.env` 值；仅以键名/示例键说明 |

> 证据约定：路径均相对 `agent-plugins/`；跨仓库路径标 `E:\dify实战\...`。所有"实测"均附命令或文件行号，未提供证据的数字不写入结论。

---

## 0. 总体结论

**结论一句话：代码侧的真实基线比文档写的更"新"，仓库卫生状况比根目录结构图写的更"差"；前端与后端接口是对齐的，但前端没有任何自动化回归，两个前端（真前端 + 设计稿）已成双份资产；双路线冗余主要沉淀在 prompt/seed/评测与备份目录里，真正的工程病灶是"跨仓库依赖未入版本库 + 测试清理静默失败"。**

关键事实（证据见后文各节）：

1. **死代码确认**：`frontend-redesign/index.html`（743 行 / 48,758 B，纯 mock、零 fetch）在 agent-plugins 内 **0 处代码引用**；全工作区只有根目录 `仓库结构图.html:281` 与 `.workbuddy/memory/*` 两篇笔记提到它。它与 `platform_app/index.html`（906 行 / 48,081 B）是同一套 6 页面 + 登录页的两份完整实现。
2. **测试残留仍在持续再生**：根目录 125 个残留目录（4.58 MB）+ `platform_app/tests/_tmp/` 173 个目录（20.00 MB）= **298 目录 / 约 24.6 MB**；其中 **58 个是今天 11:55–12:41 的基线跑测新产生的**（根目录 36 个 + `_tmp` 22 个），说明"清理失败"是**现役缺陷**，不是历史遗留。
3. **根因已定位并可复现**：fixture 用 `shutil.rmtree(tmp, ignore_errors=True)` 清理，但 SQLite 连接尚未 `close()`；Windows 下句柄占用使删除失败、而 `ignore_errors=True` 吞掉异常。实验证明：连接打开时 `rmtree` 后目录与 `-wal/-shm` 全留；连接关闭后 SQLite 自行删掉 `-wal/-shm`，只剩 `kb.sqlite`——**这正是残留目录的组成**（kb_test_* 46/49 恰好只含 `kb.sqlite + kb_fake.sqlite`，且全仓库残留中 `-wal/-shm` 计数为 0）。
4. **文档口径批量失真**：guard 29→35、test_router 24→26、selftest_metrics 46→55、dml 模板 5→8、`run_all_tests` 套件 7/31→38（offline 27 + db 8 + llm 3）。根目录两张"一图看懂"与结构化文档的数字也已过期（残留 85→125、套件 25/17→35/38）。
5. **平台文档自相矛盾**：`platform_app/KNOWLEDGE_CACHE.md` 仍写"三层含编辑距离 ≥0.82 模糊匹配"，但代码 `qcache.lookup()` 只返回 `exact / syn / sqlfp`（无 fuzzy），同目录 `MATCHING_STRATEGY.md` 明确写"已删掉模糊匹配"；两份文档不可能同时为真。
6. **跨仓库可复现性 P0 级缺陷**：`orchestrator/llm.py:74` `import llm_breaker`、`orchestrator/tests/test_llm_breaker.py:26` 无条件 `import llm_breaker`，而 `excel2mysql/llm_breaker.py` **从未被 excel2mysql 仓库提交过**（`git -C excel2mysql log --all -- llm_breaker.py` 为空，`git status` 显示 `?? llm_breaker.py`）。干净克隆 excel2mysql 后，agent-plugins 的 offline 套件 `test_llm_breaker` 会 import 失败——**"27/27 基线"无法从已提交代码复现**。
7. **前端安全面"基本收敛但边界脆弱"**：`esc()` 已覆盖 `& < > "`，用户/助手内容均先转义；但 `esc()` **不转义单引号**，且有 6 处**未转义 ID 直接拼进单引号 `onclick`**（依赖服务端 ID 格式为 `s_<ms>_<hex>`/`p_<uuid>` 的安全约定）；服务端未下发 CSP / X-Frame-Options / X-Content-Type-Options。
8. **接口一致性良好**：前端 24 个 API 字面量在 `server.py` 中全部存在，看板/知识库/采集/审计各接口的返回字段与前端渲染字段逐项对齐；问题不在接口，而在"文档把没做的页面写成了已做"（失败原因/意图热点两个后端接口存在，但前端看板未渲染）。

严重度分布：**P0 × 4、P1 × 8、P2 × 8**（见第 6 节）。

---

## 1. 死代码 / 重复资产清单

### 1.1 `frontend-redesign/index.html`：第二个完整前端（设计稿）

| 项 | 事实 | 证据 |
|---|---|---|
| 体量 | 743 行 / 48,758 B；与真前端 `platform_app/index.html`（906 行 / 48,081 B）同量级 | `(Get-Content frontend-redesign/index.html).Count`；Python 行数统计 |
| 性质 | 纯 mock 前端：页面内自述"全部数据均为本地 mock。没有任何 fetch / XMLHttpRequest" | `frontend-redesign/index.html:347`、`MOCK` 常量 `:349` |
| 覆盖范围 | 与真前端相同的 6 页面（对话/看板/审计/沉淀/知识库/采集监控）+ 登录遮罩 + 角色切换 | `:227`、`:286`、`:330`、`:611`、`:663`、`:673`、`:683`、`:704` |
| 代码引用 | **0**（agent-plugins 内无任何 import/链接/服务端路由指向它；`server.py` 只服务 `platform_app/index.html`） | `git grep -n -I frontend-redesign -- ':!frontend-redesign'` → 0 行；`server.py:1712-1718` |
| 非代码引用 | 3 处：根目录 `E:\dify实战\仓库结构图.html:281`（标注"纯 MOCK 设计稿，零 fetch，不接后端"）、`.workbuddy/memory/2026-11-19.md:89`、`.workbuddy/memory/2026-11-21.md:31` | 全工作区文本扫描（排除 `.venv/.git/__pycache__`） |
| 版本状态 | 已跟踪；由 `815beec feat: 基线归拢` 与真前端重写同一次提交入库 | `git log --diff-filter=A -- frontend-redesign/index.html` |

**处置建议：保留但归档**（不要删：它是真前端重写的设计依据，根目录图也引用它）。建议移到 `docs/ui/frontend-redesign-mock.html` 或 `docs/design/`，并在 `platform_app/README.md`「目录」节注明"设计稿，勿在真前端上找同步逻辑"。若直接删除，应先改 `仓库结构图.html:281` 引用；两者不存在运行依赖。

### 1.2 `excel2mysql` 根目录 `prompt_*.txt`：8 个版本，2 个字节相同

| 文件 | 大小(B) | MD5/SHA 关系 | 引用计数（agent-plugins 跟踪文件） | 引用计数（全工作区） |
|---|---|---|---|---|
| `prompt_v3.txt` | 25,279 | 与 `prompt_final.txt` **字节完全相同** | 0 | 0 |
| `prompt_final.txt` | 25,279 | 权威版 | **5 个文件** | 6 |
| `prompt_final2.txt` | 26,140 | 不同 | 0 | 0 |
| `prompt_clean.txt` | 25,421 | 不同 | 0 | 0 |
| `prompt_v4.txt` | 25,552 | 不同 | 0 | 0 |
| `prompt_compact.txt` | 25,548 | 不同 | 0 | 0 |
| `prompt_slim.txt` | 22,884 | 不同 | 0 | 0 |
| `prompt_v5.txt` | 23,789 | 不同 | 0 | 0 |

- 唯一被引用的 `prompt_final.txt` 引用点：`data/faq/excel_import/faq_口径.md:3`、`faq_字段语义.md:3`、`faq_防错.md:3`（"来源：…excel2mysql/prompt_final.txt"）、`plugins/nl2s/README.md:125`、`plugins/nl2s/faq_import.py:5,16`。
- excel2mysql 仓库内部对这 8 个文件 **0 引用**（`: 0 files`），即它们是 11-18 当天 prompt 瘦身实验的产物快照。
- 搜索命令：`git grep -l -I -- prompt_final.txt`（agent-plugins 内 5 文件）；`git -C E:\dify实战\excel2mysql grep -n "prompt_.*\.txt"` → 0 命中。

**处置建议：保留 `prompt_final.txt`（下游 FAQ 溯源锚点，且 `faq_import.py` 是它的消费入口）**；其余 7 个 + 与之重复的 `prompt_v3.txt` 建议归档到 `excel2mysql/docs/prompt-history/`（不要丢：这是"prompt 长度取决于模型能力"结论的过程证据），并在目录内加 `README.md` 写清版本顺序与淘汰原因；确认 FAQ 溯源不再补跑后，重复的 `prompt_v3.txt` 可删。

### 1.3 备份目录 / 备份文件

| 路径 | 体量 | 状态/建议 |
|---|---|---|
| `E:\dify实战\ChatBI-Dify.git-backup\`（裸 `.git` 快照，105 文件） | 0.40 MB | `git --git-dir ... log -1` = `cfd42e4 2026-11-15`，而 ChatBI-Dify 当前 HEAD `415e558 2026-11-15`，是**过期快照**。建议归档或删除（ChatBI 自身 `.git` 0.79 MB 尚在） |
| `E:\dify实战\excel2mysql\_backup_20261117_123549\` | 0.72 MB / 14 文件（含 `.env.bak`） | 建议归档；`.env.bak` 含密钥风险，**不要**进任何版本库（excel2mysql `.gitignore` 需确认覆盖） |
| `E:\dify实战\excel2mysql\_backup_handover_20261117_234301\` | 0.80 MB / 7 文件 | 同上，交接快照，建议归档 |
| `E:\dify实战\ChatBI-Dify\src\demo_server.py.bak_20261117_140529` | 14.6 KB | 已被 `.gitignore` 忽略？实为 `git status` 里 `??`；建议删（demo_server.py 已在库中） |
| `agent-plugins/data/platform/platform.db.bak_before_auth` | 311 KB | 被 `.gitignore:34 data/platform/*.bak*` 覆盖，未进库；建议一次性清理（改了 auth 之后的旧库快照，无回滚价值时） |
| `agent-plugins/_backup_*/` | 当前 0 个 | `.gitignore:31` 已预留忽略规则，规范正确 |

### 1.4 无引用 / 半死代码（本次确认）

| 对象 | 位置 | 证据 | 建议 |
|---|---|---|---|
| `INDEX_HTML = ""` 死变量 | `platform_app/server.py:1721` | 全仓库仅此 1 处定义、0 处读取；注释称"启动时加载"，实际每请求 `_load_index()`（`:1409`） | 删除变量与注释（避免误导"改 html 要重启"） |
| `HARVEST_SKIP` 字典 | `platform_app/server.py:875-885` | 全仓库 0 处读取；其中 `duplicate` 原因码**代码永不会产生**（`store.py:1031` 注释却说"监控里记为 duplicate"，实际 `_harvest_if_good` 走 `pid is None` 分支记为 `fail/exception`，`server.py:951-952`） | 删除或改成前端/文档共用常量（见 4 节 HARVEST 失真） |
| `platform_app/analysis.py` 兼容层 | 16 行 | `git grep "platform_app.analysis|from platform_app import analysis"` → 0 引用（`orchestrator/main.py:395` 已改 `from . import analysis`） | 可删；若要保留，README 注明"仅外部脚本兼容" |
| `platform_app/stats_report.py` | 4,010 B | 除自身 docstring 外，agent-plugins 内 **0 处文档/代码引用**（CLI `python -m platform_app.stats_report` 可跑） | 保留（运营成本报表入口）但补进 `platform_app/README.md` 接口/工具表 |
| `_kb_work/js_part1/2/3.txt`、`js_kb.txt`、`js_monitor.txt`、`html_head.txt` | 6 文件 / 23.2 KB | 与当前 `index.html` 对应脚本块相似度仅 0.17–0.43（Python `difflib` 实测），是前端改造过程的旧片段，已被 `index.html` 取代 | 随 `_kb_work` 归档即可（该目录 README 已声明"不是产品代码"） |
| `E:\dify实战\mysql-seed\` | 5 文件 / 31.8 KB | 全工作区 **0 引用**；`shop_seed.sql` 与 `ChatBI-Dify/sql/seed.sql` 行级相似度 **0.948**（同一套电商 5 表数据） | 归档到 `docs/seed/` 或并入 ChatBI 的 sql 目录；不要作为"主线依赖"叙事 |

### 1.5 双路线重复资产汇总（ChatBI-Dify / rag-dify-optimization / 主线）

| 资产 | 主线一侧 | 双路线一侧 | 重复程度 | 建议 |
|---|---|---|---|---|
| SQL 生成 prompt 演进 | `excel2mysql/prompt_*.txt` 8 版 + `data/faq` 抽离 | `ChatBI-Dify/prompts/llm1-sql-generator-v1..v3.txt`、`llm2-analyst-v1..v3.txt` 等 8 文件 | 概念重复、内容不同（`difflib` 相似度 0.0）；但"多版本快照"模式重复 | 两边都在仓库内标注"历史版本、不进运行时" |
| 种子数据 | `excel2mysql` 导入的 `excel_import`；`mysql-seed/shop_seed.sql` | `ChatBI-Dify/sql/seed.sql` | **0.948 行级重复** | 保留一份（建议 ChatBI 侧），`mysql-seed` 归档 |
| 评测集/评测脚本 | `plugins/nl2s/tests/eval_*.py` + `results/*.json` | `ChatBI-Dify/tests/eval_50.py`/`eval_react.py` + `results/eval_50.json` 等 6 份 | 方法论重复、数据不同 | ChatBI 明确"实验台"，不要把两份评测数字混用 |
| 起服务 demo | `platform_app/server.py` | `ChatBI-Dify/src/demo_server.py`、`rag-dify-optimization/src/demo_server.py` | 3 个 demo server；ChatBI 与 rag 两份相似度 0.371（Python `difflib`） | 收敛到一支"实验台启动器"或直接标注 legacy |
| RAG 方法/评测 | `plugins/kb`（父子分段 + BM25/向量混合） | `rag-dify-optimization`（父子分段实验 + Hit@k 评测） | 方法同源、实现不同；`MATCHING_STRATEGY.md:45`、`plugins/kb/README.md:49` 已引用其结论 | 保持"文档引用、代码不复用"，不要再双向拷贝脚本 |
| 独立仓状态 | agent-plugins 干净（仅 audit 产物未跟踪） | ChatBI-Dify `M src/demo_server.py` + `?? *.bak`；excel2mysql `M README.md`、`M excel2mysql.py`、`?? llm_breaker.py` | 双路线 git 工作区不干净 | 见 5.3：先提交/明确忽略，再谈边界 |

引用统计命令（可复跑）：

```powershell
# 1) frontend-redesign 代码引用（应为 0）
git grep -n -I frontend-redesign -- ':!frontend-redesign'
# 2) prompt 版本引用
git grep -l -I -- prompt_final.txt ; git -C E:\dify实战\excel2mysql grep -n "prompt_.*\.txt"
# 3) 双路线目录引用（agent-plugins 内）
git grep -n -I "ChatBI-Dify|rag-dify-optimization|_kb_work|mysql-seed"
# 4) 无引用模块启发式
#    （对每个非测试 .py：grep "import <stem>|from <pkg> import <stem>|<stem>." 计数）
```

---

## 2. 测试残留治理

### 2.1 现状（数量 / 体积 / 今日再生）

| 组 | 目录数 | 文件数 | 体积 | 组成（实测） | 今日（11-21）新增 |
|---|---|---|---|---|---|
| `kb_test_*` | 49 | 95 | 2.05 MB | 49×`kb.sqlite` + 46×`kb_fake.sqlite`（46 组双文件） | 10 |
| `team_kb_*`（含 `team_kb_rel_*`） | 49 | 84 | 1.64 MB | 49×`kb.sqlite` + 35×`empty_kb.sqlite` | 20 |
| `team_platform_*` | 22 | 22 | 0.43 MB | 22×`kb.sqlite` | 10 |
| `team_cache_*` | 4 | 4 | 0.44 MB | 4×`t.db`（112 KB/个，11-19 遗留） | 0 |
| `tmptjf2_98x` | 1 | 1 | 0.02 MB | `kb.sqlite`（11-19 19:20 遗留） | 0 |
| **根目录小计** | **125** | 206 | **4.58 MB** | — | **36** |
| `platform_app/tests/_tmp/` | 173 | 194 | **20.00 MB** | 87×`cache_*` + 86×`cachever_*`（各 1 个 151,552 B 的 `.db` + 少量 `.json/.txt`） | **22** |
| **合计** | **298** | **400** | **≈24.6 MB** | — | **58** |

- 统计命令：`Get-ChildItem -Directory kb_test_*` 等分组 + `Measure-Object Length -Sum`；`platform_app/tests/_tmp` 用 Python `rglob`。
- "今日新增"判断：目录 `LastWriteTime >= 2026-11-21`（根目录）与 `>= 12:00`（_tmp）；最新一批为 `team_platform_5i2xqd6x 12:38:05` / `team_kb_91b73x1g 12:38:10`，**与 HEAD 提交、基线跑测时间吻合**。
- 结论：**这不是一次性遗留，而是每跑一轮 offline/db 基线就新增约 4 个根目录残留 + 2 个 `_tmp` 残留**（本轮 36/4≈9 轮、22/2=11 轮量级）。

### 2.2 生成来源：哪些 fixture 没清干净

| 残留前缀 | 生成代码 | 创建点 | 清理点 | 为什么漏 |
|---|---|---|---|---|
| `kb_test_*` | `plugins/kb/tests/selftest_kb.py` 的 `t_store` / `t_retriever` / `t_plugin_contract` | `:68`、`:101`、`:127` `tempfile.mkdtemp(prefix="kb_test_")` | 各自 `finally: shutil.rmtree(tmp, ignore_errors=True)`（`:84`、`:122`、`:198`） | **`t_plugin_contract` 创建了两个库（`kb.sqlite` + `kb_fake.sqlite`）且全程通过 `kbplugin.run()` 新建 `KBStore()`——`plugins/kb/plugin.py:190/211/238` 创建后从不 `close()`**；清理时句柄未释放 → 删除失败 → 静默吞错。残留中 46/49 恰为"双文件"组，其余 3 个为单文件组 → 与 `t_plugin_contract` 一一对应 |
| `team_kb_*`、`team_kb_rel_*` | `tests/team/test_kb_rbac.py` / `test_kb_relevance.py` | `test_kb_rbac.py:26`、`test_kb_relevance.py:18` | `tearDownClass` rmtree（`:46`、`:29`） | 两个用例都经 `plugin.run()` / `server._try_kb_direct` 触发 `KBStore()` 未关闭；`test_kb_rbac` 还额外生成 `empty_kb.sqlite`（`:69` 空库分支） |
| `team_platform_*` | `tests/team/test_platform_smoke.py` | `:27` | `tearDownClass` rmtree（`:58`） | 冒烟测试走真实 HTTP `/api/chat` → kb 直通/插件路径同样 `KBStore()` 未关闭；`seed_kb()` 本身有 `st.close()`（`helpers.py:84`），故不是 seed 的锅 |
| `team_cache_*` | `tests/team/test_cache_time.py` / `test_cache_quality.py` | `:32` / `:51` | `finally` rmtree（`:54` / `:64`） | 11-19 那 4 个是 **`Store` 未 `close()` 先 `rmtree`** 的历史快照（现在代码在 `finally` 里 `st.close()` 后才删，11-21 已不再新增，说明修复方向正确） |
| `tmptjf2_98x` | 一次性手工/临时脚本产物（无 `mkdtemp` 前缀匹配） | 11-19 19:20 | 无 | 手工调试遗留，一次性清理即可 |
| `cache_*` / `cachever_*`（`_tmp`） | `platform_app/tests/selftest_cache_match.py:68`、`selftest_cache_version.py:32` | 前缀 `cache_` / `cachever_`，显式 `dir=platform_app/tests/_tmp` | `:92` / `:87` rmtree(ignore_errors=True) | 同机制：`Store(dbp)` 打开后**未 `close()` 就 rmtree**（`selftest_cache_match.py:71-92`、`selftest_cache_version.py` 同构）。`stats_*`/`gatepersist_*` 未出现在残留中，对比说明是"打开连接的那两个套件"在漏 |

> 代码层面最该修的单一入口：`plugins/kb/plugin.py` 的 `status`（`:190`）、`ingest`（`:211`，且 `_ingest_one` 提前 `return`）、`search`（`:238`，且命中为空/异常分支直接 `return`）三处都没有 `try/finally: store.close()`；`KBStore.close()` 已实现（`kbcore/kbstore.py:133-140`）但调用方不用。

### 2.3 清理失败机制：独立复现实验（仓库外临时目录，已验证即清理）

```
before rmtree: files= ['kb.sqlite', 'kb.sqlite-shm', 'kb.sqlite-wal']
after rmtree (still open): exists= True files= ['kb.sqlite', 'kb.sqlite-shm', 'kb.sqlite-wal']
after close: files in dir= ['kb.sqlite']
```

结论：Windows 上 **连接未关 → 目录删不掉**；进程退出/连接关闭后 SQLite 自行删除 `-wal/-shm`，**只留 `.sqlite`**，与仓库里 298 个残留目录的组成完全一致（全仓库残留目录内 `-wal/-shm` 文件数 = 0）。这就是"为什么目录时间戳是今天、内容却像刚建好的空库"的完整解释。

### 2.4 影响面（如实，不夸大）

| 面 | 影响 | 证据/说明 |
|---|---|---|
| git 提交/status | **当前已被控制**：`.gitignore:37,39,44-47` 已覆盖 `_tmp/`、`tmp*`、`kb_test_*/team_kb_*/team_platform_*/team_cache_*`；`git status --porcelain` 只有 `?? results/audit/` | `git check-ignore -v` 逐条命中；根目录结构图"84 个未跟踪挂 git status"的说法已过期 |
| 启动扫描 | **无影响**：服务端只扫 `data/catalog`、`data/kb`、`data/transcripts`、MySQL 库；不递归仓库根 | `platform_app/server.py` 的 glob/os.walk 仅落在 data 子目录；`transcript.py:280,299` 限定 `data/transcripts` |
| 打包 | **潜在影响**：仓库无 Dockerfile / `.dockerignore` / pyproject / setup.py；一旦有人 `zip -r agent-plugins` 或 `docker COPY .`，会多打 24.6 MB 残留与 2 MB 备份；当前无打包配置 → 属"将来会踩" | 根目录只有 `.env.example/.gitattributes/.gitignore/README/requirements/run_all_tests.py/run_tests.bat` |
| IDE/检索/统计 | 有噪声：`git grep` 默认只查跟踪文件（不受影响），但 `ls/find/资源管理器/备份工具/杀软扫描`会被 298 个目录拖慢；`platform_app/tests/_tmp` 内 20 MB SQLite 会拉长目录树遍历与备份时间 | — |
| 误忽略风险 | `.gitignore` 用宽通配 `kb_test_*/team_kb_*/team_platform_*/tmp*`，**若将来出现真实源码目录叫 `tmp_xxx` 会被静默忽略**；且 `.gitignore:42-43` 注释称"目录内只有 kb.sqlite / kb_fake.sqlite / empty_kb.sqlite"，与实际还有 `t.db`（team_cache）不符 | `.gitignore:41-47` 注释 vs 实测组成 |
| 测试可信度 | 残留会让人以为"套件没跑完/崩了"；且**掩盖了真实资源泄漏**（kb 长驻服务每请求开连接不关 → 句柄/文件描述符泄漏、WAL 增长） | 见 2.2 单入口 |

### 2.5 修复方向（只给建议，不执行）

1. **代码层（根因，P0）**：`plugins/kb/plugin.py` 三处 `KBStore()` 全部改 `try/finally: store.close()`（或 `contextlib.closing(KBStore())`）；`_ingest_one` 的失败早退也要关。
2. **fixture 层（P0）**：统一改 `unittest` 风格——`addCleanup(store.close)` 在 `addCleanup(shutil.rmtree)` **之前**注册（cleanup 后进先出）；或 `with closing(Store(dbp))`；清理去掉 `ignore_errors=True`，改为捕获后打印 `[残留] <path>: <err>`（至少让失败可见）。`platform_app/tests/_tmp` 两个套件与 `tests/team` 5 个 fixture 同改。
3. **一次性清理脚本（建议，不执行）**：新增 `tools/clean_test_residue.py`，默认 dry-run：
   - 只匹配白名单前缀：`kb_test_*`、`team_kb_*`、`team_platform_*`、`team_cache_*`、`tmptjf2_*`、`platform_app/tests/_tmp/*`；
   - 删除前校验"目录内只有 `.sqlite/.db/.json/.txt`"且路径在仓库根/`_tmp` 下；
   - `--apply` 才真删，输出回收空间；先跑一次拿到 ~24.6 MB 基线。
4. **`.gitignore` 收口（P2）**：保留现有规则；把 `tmp*` 收窄为 `tmp*/` + 明确注释（避免误伤 `templates/` 类命名）；补 `results/audit/`（当前唯一 `??`）或明确提交审计报告；修正 `.gitignore:42-43` 的"只含 kb.sqlite"注释。
5. **CI 守门（P1）**：`run_all_tests.py` 末尾加一条"残留增量检查"：跑前记录 `glob` 集合、跑后差集报警（避免再次静默积累）。

---

## 3. 前端问题（`platform_app/index.html`）

### 3.1 单文件耦合量化

| 指标 | 实测 | 说明 |
|---|---|---|
| 体量 | 906 行 / 48,081 B | 单文件承载 HTML+CSS+JS |
| 样式 | 5 个 `<style>` 块，CSS 15,237 字符 | 无外链 CSS |
| 脚本 | **7 个 `<script>` 块**，JS 25,426 字符 | 按"工具/登录/会话/聊天/看板/审计沉淀/知识库采集"人为切段；共享状态 `SID/PERM/USER/SESSIONS/BUSY/ACTIVE_VIEW` 为全局变量（`:345-347`） |
| 函数 | 50 个 `function` 声明、105 个 `const/let/var` 顶层声明 | 全部挂在全局作用域 |
| API 字面量 | 24 个 `/api/...` | `fetch` 集中在 `api()`（`:355-362`）+ 3 个裸 `fetch`（`:807`、`:848`） |
| 渲染方式 | 15 处 `innerHTML` 直接拼串 | 无虚拟 DOM、无模板引擎；`msgHtml()`/`card()` 为字符串模板函数 |
| 依赖 | 0（无 CDN/无构建/无 package.json） | 优点：部署零成本；代价：无模块化/无 tree-shake/无类型检查 |

**耦合点**：视图状态（`show()`）、数据加载（`loadDashboard/loadKB/...`）、渲染（字符串拼接）、API 调用（`api()`）、认证状态（`refreshPerm()`）全部在同一个作用域；任何一处改字段名（如后端 `success_rate`）都可能同时影响 6 个页面。单文件 48 KB 已超过"一次能完整读完"的舒适区（本报告用分段读才看全）。

### 3.2 安全 / XSS 面（结论：当前可利用性低，边界脆弱）

| 检查点 | 事实 | 证据 |
|---|---|---|
| 统一转义函数 | `esc()` 转义 `& < > "`，**不转义 `'`** | `index.html:363-364` |
| 用户/助手正文 | 先 `esc()` 再有限 Markdown 渲染（`md()` 开头 `s=esc(src)`） | `:379-421`；`plain()` `:422` |
| 代码块 | 先整体转义，占位符回填 `<pre>`，无旁路 | `:382-383,419` |
| 链接 | 只允许 `https?:` 协议 + `rel=noopener`，无 `javascript:` | `:389` |
| 危险 API | 无 `eval` / `new Function` / `document.write` / `insertAdjacentHTML` | 全文检索 0 命中 |
| 未转义插值（6 处） | ① `:558` `onclick="openSession('+s.id+')"`；② `:561` `delSession(...,'+s.id+')`；③ `:650` `confirmOp('+meta.pending_id+')`；④ `:651` `cancelOp('+meta.pending_id+')`；⑤ `:800` `delSaved('+q.id+')`；⑥ `:834` `delPattern('+p.id+')` | 当前安全：`s.id = "s_<ms>_<4hex>"`（`store.py:create_session`）、`pending_id = "p_<uuid4hex>"`（`gate.py:99`）、`q.id/p.id` 为自增整数；**一旦 ID 生成规则改成可含引号（如用户自定义会话标题做 id）即变成属性注入** |
| 单引号上下文 | `:618`、`:628` 把 `esc(e.t)` 放进 `onclick='...'`——`esc` 不转义 `'`；当前 `EXAMPLES` 是常量（`:610-615`），无用户输入 | 潜在坑，不是现网漏洞 |
| 安全响应头 | 无 `Content-Security-Policy` / `X-Frame-Options` / `X-Content-Type-Options`；仅 `Content-Type` + `Cache-Control: no-store` | `server.py:_send_json/_send_html` |
| Cookie | `HttpOnly; SameSite=Strict` 已到位 | `auth.py:173-181` |
| 结论 | **当前无已知可利用 XSS**（用户内容全部先转义、ID 来自服务端受控格式）；风险在"约定安全"而非"机制安全"，属 P2，建议 `esc()` 补 `'`、改 `data-*` + 事件委托、加 CSP | — |

### 3.3 与后端接口一致性（对照 `server.py` 路由）

- 前端 24 个 API 字面量 **全部存在**：login/login-demo/logout/password/role/users/sessions(+id)/dbs/health/chat/pending-confirm/cancel/audit-writes/saved(+id)/stats-summary/questions/kb-stats/patterns(+id)/candidates/promote/harvest。`/api/sessions/<id>/export` 由 `window.open`（`:574`）调用；`fetch` 无遗漏。
- 返回字段逐项核对通过：`usage_summary`（total/ok/success_rate/avg_ms/avg_hops/avg_prompt/by_plugin/by_dept/days）、`top_questions.items`、`cache_stats`（hits/ok_hits/saved_ms/patterns/stale/days）、`top_patterns.items`（hit_count/success_count/fail_count/stale/verified/tables）、`_kb_candidates.items`（count/avg_ms/suggest/question）、`harvest_stats`（success_rate/healthy/ok/fail/skip/should_harvest/by_reason/recent_failures）、`write_audit.items`、`list_saved_queries.items` —— 与前端 `card()/表格` 取用的键逐一对上。
- **后端有、前端未消费的 8 个入口**：`GET /api/sessions/<id>/traces`、`GET /api/pending`、`GET /api/audit`（旧版全量审计，前端只用 `/api/audit/writes`）、`GET /api/stats/failures`、`GET /api/stats/intents`、`GET /api/kb/lookup`、`GET /quick`（书签式登录，走浏览器地址栏而非 JS）、`POST /api/saved`（前端沉淀走 `/api/kb/promote`）。这些被 `api-gateway/openapi.json`（32 路径）与 SDK 覆盖，**不是死接口**，但前端页面没消费 → 与文档"看板含失败原因/意图热点"矛盾（见第 4 节 D-13）。
- **不一致点**：`saveQuery()` 与 `promote()` 把 `db` **硬编码为 `"excel_import"`**（`:774`、`:843`），而页面有库选择器 `dbSel`（`:528-543`，支持 `dbs` 多库）；在 `demo_aftersale` 等库上点"沉淀"会写入错误的库。建议改为 `dbSel.value || d.default || "excel_import"`。

### 3.4 重复实现

1. **整份 UI 重复**：`frontend-redesign/index.html`（743 行 mock）vs `platform_app/index.html`（906 行真实）；两份都实现 6 页面 + 登录 + 角色切换，样式令牌（`--bg/--blue/--line` 等）同名同值。→ 归档 mock，并在真前端加"设计稿在 docs/design"注释。
2. **口径映射重复**：前端采集原因的 `mean` 映射（`:864-868`，10 项）与 `server.py:875-885 HARVEST_SKIP`（9 项）两份中文释义，**且互不一致**（前端有 `semantic_suspect` 无 `duplicate`；后端字典有 `duplicate` 无 `semantic_suspect`，且字典本身未被使用）。
3. **角色常量重复**：前端 `ROLES`（`:348-353`，id/name/desc）与 `platform_app/rbac.py:10-51`（ROLE_PLUGINS/ROLE_LABEL/ROLE_TASKS）两处硬编码；新增角色/改文案要改两处。
4. **页面清单重复**：前端 `show()` 的 `["chat","dashboard","audit","saved","kb","monitor"]`（`:469`、`:592`）与 `rbac.ROLE_PAGES`（`rbac.py:28-33`）两处；新增页面需双改。

### 3.5 零依赖前端可维护性建议

| 建议 | 动机 | 落地成本 |
|---|---|---|
| 拆成 `platform_app/static/{app.css, api.js, ui/*.js}`，`server.py` 增一条静态文件路由（仍零依赖、零构建） | 906 行单文件已影响 review；按页面拆 6 个模块后每文件 <200 行 | 中（1~2 天） |
| 事件改 `data-*` + 事件委托，去掉 6 处 inline `onclick` 与未转义 ID | 同时消除 3.2 的属性注入边界 | 低 |
| `esc()` 补 `'`（并保留现有 `& < > "`），或统一走 `textContent` | 一处改动全局生效 | 极低 |
| 加 `node --check`（拆块后）或 `jsdom` 冒烟到 `run_all_tests.py` offline 组 | 当前**前端零自动化回归**（`run_tests.bat` 只跑 Python；`team/FINAL_ACCEPTANCE.md:106` 的 `node --check` 是手工动作） | 低 |
| 加 CSP（`default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'`）与 `X-Content-Type-Options: nosniff` | 48 KB 单文件前端没有第二道防线 | 低（改 `_send_html`） |
| 沉淀/采集的 `db` 不再硬编码 | 多库选择器已存在，硬编码会写错库 | 极低 |

---

## 4. 文档失真清单（声称 vs 代码/实测）

> 说明：既有数字全部用"源码静态计数 + `results/test_report_20261119.json` 历史输出"核对；未重跑测试。凡"实际"列标注来源的均可在本仓库复算。

### 4.1 测试/数量类

| # | 文档:行 | 声称 | 实际（证据） | 级别 |
|---|---|---|---|---|
| D-01 | `README.md:108`、`:357`；`plugins/nl2s/README.md:34`、`:201` | guard 用例 **29/29** | **35**（`selftest_guard.py` AST：`CASES` 29 + `sup` 6；历史报告 `results/test_report_20261119.json` 已打印"用例 35 条"） | P1 |
| D-02 | `README.md:359` | `test_router` **24 项** | **26**（`orchestrator/tests/test_router.py` 中 `def test_` 26 个；11-19 报告还是 24，说明是之后新增用例未同步文档） | P1 |
| D-03 | `README.md:198` | `selftest_metrics` **46 条** | **55**（`results/test_report_20261119.json`、`team_baseline_db.json` 均打印"用例 55 条"；`ARCHITECTURE-REVIEW.md:20` 也沿用 46） | P1 |
| D-04 | `README.md:360` | `test_dispatch` **9 项** | **10**（`orchestrator/tests/test_dispatch.py` `def test_` 10 个） | P2 |
| D-05 | `README.md:307` | dml 现有模板 **5 个** | **8 个**（`plugins/dml/registries/tasks.json` `tasks` 字典 8 键；与 `README.md:311-315` 只列 5 行矛盾） | P1 |
| D-06 | `README.md:364` | "**7 个套件**，失败 0"；`ARCHITECTURE-REVIEW.md:265` "现有 47 项回归"；`ARCHITECTURE-REVIEW.md:320` "CI 跑现有 7 套测试" | `run_all_tests.py` 的 `SUITES` = **38**（offline 27 / db 8 / llm 3） | P1 |
| D-07 | `team/FINAL_ACCEPTANCE.md:5`、`:81` "31/31 套件"；`team/REPORT.md:17`、`:88-89` "20/20 套件 / 原 15 套件" | 各文档写作时点不同、均过期；当前全量 38 套件（offline 27 + db 8 + llm 3） | P2 |
| D-08 | `E:\dify实战\仓库结构图.html:157` | "25 回归套件（offline+db）" | **35**（27+8）；`架构业务图-一图看懂.html:252` "17 套自动化用例" 同样是旧数 | P2 |
| D-09 | `E:\dify实战\仓库结构图.html:155`、`:156` | "95 核心 .py 文件"、"4,277 五个主文件行数" | 核心 .py（排除 `/tests/`）= **88**；全 .py=128；若取 `server.py 1839+store.py 1219+main.py 644+router.py 629+metrics.py 559` = **4,890** 行 | P2 |

### 4.2 平台行为/鉴权类

| # | 文档:行 | 声称 | 实际（证据） | 级别 |
|---|---|---|---|---|
| D-10 | `platform_app/ROLES_AND_DASHBOARD.md:148` | 边界"**无登录** / 前端切身份，未做认证，上生产要接 SSO" | 已有服务端会话 + PBKDF2 口令 + HttpOnly Cookie（`auth.py:173-181`、`server.py:1542-1573`）；同目录 `platform_app/README.md:16-37` 自己就是对的 → 两文档互相打架 | P1 |
| D-11 | `platform_app/ROLES_AND_DASHBOARD.md:35` | "默认账号（**无登录系统前**靠前端切换身份）" | 登录已存在；前端不再切身份（`server.py:1482-1485` 注释"角色来自会话"） | P1 |
| D-12 | `platform_app/ROLES_AND_DASHBOARD.md:136` | `GET /api/role?user=<id>` | 实际 `/api/role` **忽略 `user` 参数**（`server.py:1482-1485`：`{"user": user, "perm": ...}` 来自会话） | P2 |
| D-13 | `platform_app/ROLES_AND_DASHBOARD.md:59-68` | 看板含"失败原因归类、意图热点"两个模块（"五个模块"却列 6 行） | 前端 `loadDashboard()`（`index.html:743-771`）只渲染总览卡片 + 插件分布 + 部门分布 + 高频问题 **4 块**；`/api/stats/failures`、`/api/stats/intents` 后端存在但前端零消费 | P1 |
| D-14 | `platform_app/ROLES_AND_DASHBOARD.md:26-31` | 角色页面矩阵：boss=对话/看板/审计/沉淀；analyst=对话/看板；ops=对话/审计 | `rbac.py:28-33`：boss 还有 `kb`、`monitor`；analyst 还有 `kb`；ops 只有 `chat/audit`（ok）。前端按 `PERM.pages` 隐藏导航，实际可见页与文档不一致 | P2 |
| D-15 | `platform_app/README.md:151` | "单机单进程 / **待确认队列在内存，重启丢失**；多实例要换 Redis" | 已落库：`confirm_task` 表 + 状态机（`gate.py:1-40`、`server.py:49 GATE = Gate(STORE)`、`gate.py:99-120`），重启不丢；多实例仍是 SQLite 单写者（描述后半句仍成立） | P1 |
| D-16 | `platform_app/README.md:137-145` | 目录只列 `server/store/gate/index` 4 项 | 实际 `platform_app/` 有 11 个 `.py` + 6 个 `.md`（auth/rbac/qcache/context/analysis/transcript/stats_report…） | P2 |
| D-17 | `platform_app/KNOWLEDGE_CACHE.md:17-33`、`:56-62` | 三层匹配含 **编辑距离 ≥0.82 模糊匹配**（并给 0.96/0.91/0.83 实测） | `qcache.lookup()` 只返回 `exact`（`:369`）/`syn`（`:379`）/`sqlfp`（`:394`）；`git grep "SequenceMatcher\|0.82" platform_app/qcache.py` 仅命中注释"第一版用过，已删"。同目录 `MATCHING_STRATEGY.md:1,48-60,115` 明确写"删掉模糊匹配，宁可漏命中" | **P1（两文档自相矛盾）** |
| D-18 | `platform_app/HARVEST_MONITOR.md:28-43` | 原因码 **9 种**（含 duplicate 含义） | 实际可产生 11 个 reason：`HARVEST_SKIP` 9 键（含 `duplicate`）+ `semantic_suspect`（`server.py:941`，不在字典里）+ `stored`（`:953`）；而 `duplicate` 分支**不存在**（`store.py:1031` 注释与代码不符） | P1 |
| D-19 | `platform_app/README.md:64-83` | "接口"表列 16 条 | 前端实际使用 24 条；表中缺 `/api/users`、`/api/dbs`、`/api/role`、`/api/stats/*`、`/api/audit/writes`、`/api/saved`、`/api/kb/*`；同时列了前端不用的 `/api/audit` | P2 |

### 4.3 架构状态类（根目录文档）

| # | 文档:行 | 声称 | 实际（证据） | 级别 |
|---|---|---|---|---|
| D-20 | `ARCHITECTURE-REVIEW.md:14` | "认证、数据权限、多实例、可观测、配置外置、部署——**这六项当前全部缺失或被绕过**" | 认证/配置外置已完成（同文 `:18` 自己写"P0 已完成 4 项"；`auth.py`、`.env.example` 为证）；应改为"六项中 2 项已补、4 项仍缺" | P1 |
| D-21 | `ARCHITECTURE-REVIEW.md:75`、`:182-183`、`:280` | "HTTP 层**无鉴权**，角色由请求体 `user_id` 决定 / 前端传 user_id" | 已会话化：`server.py:1585 _require_user()`，登录后忽略请求体身份（`auth.py:6-9`） | P1 |
| D-22 | `ARCHITECTURE-REVIEW.md:79` | "状态在进程内存（待确认队列）→ 重启丢失" | 已落 `confirm_task`（`gate.py:24-40`、`server.py:49`）；仍保留"多实例不共享"部分成立 | P1 |
| D-23 | `ARCHITECTURE-REVIEW.md:81`、`:367` | "**无 git** / 改坏无法回溯，P0-5 今天就做" | agent-plugins 已有 git：**26 个提交**（HEAD `f130d2f`），`.git` 2.18 MB；同文 `:320` 又写"git 已完成（4 提交）"——文档内部自相矛盾且数字过期 | P1 |
| D-24 | `ARCHITECTURE-REVIEW.md:320` | "git 已完成（**4 提交**）；CI 未接" | 实际 26 提交；CI 仍未接（`run_tests.bat` 手动）——后半句成立 | P2 |
| D-25 | `模块审计与高危风险-20261119.md:28`、`:34`、`:36`、`:38` | auth.py **64 行**；pluginlib **3 文件 177 行**；nl2s **9 文件 2,354 行**；metrics **461 行** / qcache **374 行** / index.html **26.5 KB** | 实际：auth.py **241 行**；pluginlib **4 文件 229 行**；nl2s **16 文件 4,412 行**；metrics **559 行** / qcache **463 行** / index.html **48,081 B（46.9 KB）** | P2 |
| D-26 | `模块审计与高危风险-20261119.md:14`、`:16`、`:75-93` | 开头仍以现状口吻写"默认口令 demo1234、登录无限速、一键沉淀必失败"等 | 同文末尾 `:410-417` 已逐条标 ✅ 修复；但**开头无"整改前快照/已修复"横幅**，读者只看前 100 行会误判 | P2 |
| D-27 | `E:\dify实战\仓库结构图.html:180-184` | "85 个残留目录（约 3.7 MB）…kb_test 41 / team_kb 28 / team_platform 12 / team_cache 4；`.gitignore` 只忽略 `tmp*/`；84 个未跟踪挂 git status" | 实测 125 个 / 4.58 MB（49/49/22/4 + tmptjf2 1），另加 `_tmp` 173 个 / 20 MB；`.gitignore:37,39,44-47` 已全覆盖；`git status --porcelain` 仅 `?? results/audit/` | P1 |
| D-28 | `E:\dify实战\架构业务图-一图看懂.html:198`、`:204`、`:252` | 接入层"API Key / Token 双鉴权、限流"；能力层列 `metrics 指标`、`export 导出`、`stock-flow`；"17 套自动化用例" | 网关实际是 **Cookie + X-API-Key**（`gateway.py:11-22`，API Key 换取服务端会话 Cookie，无独立 Token 模型）；"限流"只是把后端 429 透传（`gateway.py:70,366`），网关无自身限流器；`export` 插件不存在（`plugins/` 仅 e2s/nl2s/dml/kb），`metrics` 是 nl2s 子模块、`stock-flow` 是独立服务；套件 38 | P2 |

### 4.4 双路线/子项目 README

| # | 文档 | 结论 | 证据 |
|---|---|---|---|
| D-29 | `E:\dify实战\_kb_work\README.md` | **准确**：自述"一次性调查脚本、不进任何 git 仓库、不要在这里加功能；产品在 ../agent-plugins" | `README.md:1-6`；与 `team/REPORT.md:38` 边界一致 |
| D-30 | `E:\dify实战\excel2mysql\README.md`（44 KB） | **单向依赖未文档化**：全文 0 处提 `agent-plugins`/`platform_app`；而 agent-plugins 有 86 处引用 excel2mysql（86 tracked refs：`EXCEL2MYSQL_DIR`/`E2M_DIR`/`sys.path.insert`/`.env` 读取） | `grep -n "agent-plugins\|platform_app" excel2mysql/README.md` → 0；`git grep -c excel2mysql`（agent-plugins）= 86 |
| D-31 | `E:\dify实战\ChatBI-Dify\README.md`、`rag-dify-optimization/README.md` | **自洽**：README 只讲自家实验（V1/V2/V3、Hit@k 72.4%→93.1%），未声称与主线同构；`platform_app/MATCHING_STRATEGY.md:45`、`plugins/kb/README.md:49` 只引用其方法论 | 各自 `README.md:1-33` / `:1-24` |
| D-32 | `api-gateway/README.md:36`（"20 项"）、`:52`（"32 个接口"） | 32 接口准确（`openapi.json` paths=32）；"20 项"未逐条复核（e2e 内 `check()` 调用点 28，动态/循环后运行时可能 20），**不计入失真**，标注"待复核" | `json.load(openapi.json)['paths']` = 32 |

---

## 5. 可维护性建议

### 5.1 目录级处置清单（保留 / 归档 / 删除建议——仅建议，未执行）

| 路径 | 判定 | 建议动作 |
|---|---|---|
| `agent-plugins/`（仓库本体） | **保留** | 唯一的产品主线；继续作为"可交付外壳" |
| `agent-plugins/platform_app/`、`plugins/`、`orchestrator/`、`pluginlib/`、`contract/`、`api-gateway/`、`stock-flow/` | **保留** | 见 5.2 新增功能落位 |
| `agent-plugins/frontend-redesign/` | **归档** | 移到 `docs/design/` 或仓库根 `docs/ui/`；不参与运行 |
| `agent-plugins/results/`（测试报告/截图/eval json） | **保留（按需清理）** | 建议只保留 `results/audit/` 与最后一轮 `test_report*.json`；旧 `full_acceptance_*.json` 可归档到 `results/archive/` |
| `agent-plugins/results/audit/`（本轮审计产物） | 保留（应入 git 或明确忽略） | `.gitignore` 未覆盖 → 当前唯一 `??`；建议纳入版本库（审计证据） |
| `platform_app/tests/_tmp/`（173 目录 / 20 MB） | **清理（一次性）** | 修 fixture 后跑 `--apply` 清理脚本；`.gitignore:37` 保留 |
| 根目录 125 个残留目录（`kb_test_*` 等） | **清理（一次性）** | 同上；`.gitignore:39,44-47` 保留 |
| `excel2mysql/prompt_*.txt` 7 个非 final 版本 | **归档** | 移 `docs/prompt-history/`；`prompt_final.txt` 留原位（下游引用） |
| `excel2mysql/_backup_*`、`ChatBI-Dify.git-backup/`、`ChatBI-Dify/src/*.bak` | **归档/删除** | 见 1.3；`.env.bak` 类文件绝不入库 |
| `mysql-seed/` | **归档**（并入 ChatBI 或 `docs/seed`） | 0 引用 + 与 ChatBI seed 94.8% 重复 |
| `_kb_work/` | **归档（保留现状）** | 自身 README 已是准确边界声明；建议 `out/`、`_archive/` 之外的一次性 `.py` 打 zip 存档后删除（当前 128 文件仅 0.2 MB，保留成本低，可不急） |
| `E:\dify实战` 根目录架构文档 + 两张 HTML 图 | **保留（需入 git 或另建 docs 仓）** | 当前不在任何 git 仓库内（工作区根 `.git` 不存在）→ 无历史、无备份 |
| `E:\dify实战\.workbuddy/` | 保留（工具私有） | 隐藏目录含 `guard.py`、memory 笔记、`_dbg_tmp2/platform.db`；确认不被任何文档引用，避免把"运行时状态"当源码 |
| `E:\dify实战\简历素材.md`、`简历优化提示词.md` | **归档到个人目录** | 与工程文档混放，会稀释"仓库结构图"的单元定义 |

### 5.2 "新增功能模块放哪里"的约定（建议写进 `README.md`）

| 新增内容 | 落位 | 约束 |
|---|---|---|
| 新能力插件（可被 LLM 调度） | `plugins/<name>/`（`manifest.json` + `plugin.py` + `cli.py` + `tests/`） | 必须满足 `contract/plugin_protocol.md`；必须注册进 `run_all_tests.py`；**不得 import `platform_app`/`orchestrator`**；不得直连 MySQL root，默认只读账号 |
| 平台层业务（会话/权限/缓存/审计/看板） | `platform_app/<module>.py` + `.md` | 新接口必须同时更新 `platform_app/README.md` 接口表 + 前端 `index.html` + `api-gateway/openapi.json`（三处同步是当前最大漂移源） |
| 前端页面 | 现阶段仍在 `platform_app/index.html`（页面 `show()` 的 6 项 + `rbac.ROLE_PAGES` + `PERM.pages` 三处登记） | 若改动 >3 个页面，触发 3.5 的拆分计划；新增页面必须同步 `rbac.ROLE_PAGES` 与 `T` 标题映射 |
| 语义配置/口径 | `data/semantics/<db>.json` | 改完必须 `python -m plugins.nl2s.semantics_lint --db <db>` + `selftest_metrics`；**不要**回到 prompt 里写口径 |
| 知识库 FAQ | `data/faq/<db>/*.md` | 由 `faq_import.py` 生成草稿后人工校准；`NL2S_FAQ=0` 可整体回滚 |
| 一次性调查/评测脚本 | `E:\dify实战\_kb_work/`（不进任何仓库）或 `results/` | 结论必须沉淀进 `docs/*.md` 或正式测试；不要在 `_kb_work` 继续加功能（其 README 已写明） |
| 跨项目架构/方案文档 | 建议新建 `E:\dify实战\docs/`（并建 git） | 现状：根目录 7 个 `.md` + 2 个 HTML 无版本控制 |

### 5.3 monorepo 边界：`excel2mysql` 作为依赖如何隔离

现状（实测）：

- **依赖形态**：`agent-plugins` 通过 `sys.path.insert(0, E2M_DIR)` 直接 `import excel2mysql`（`plugins/dml/plugin.py:10-14`、`plugins/nl2s/db.py:20`、`orchestrator/llm.py:72-74,118-120`），并直读 `excel2mysql/.env`（`orchestrator/llm.py:180`）、共用 venv（`requirements.txt:2`）。`EXCEL2MYSQL_DIR` 可覆盖默认同级路径（`orchestrator/paths.py:15`）。
- **版本边界**：excel2mysql 有独立 git（HEAD `22101ae 2026-11-18`，78 个跟踪文件），但 agent-plugins 对其**没有任何版本声明/pin/接口约定**；excel2mysql README 完全不知道下游存在。
- **当前实际风险（P0 级可复现性）**：`excel2mysql/llm_breaker.py`（7,162 B，11-19）**从未提交**（`git -C E:\dify实战\excel2mysql log --all -- llm_breaker.py` 空、`status` = `?? llm_breaker.py`），而 `orchestrator/llm.py:74` 与 `orchestrator/tests/test_llm_breaker.py:26` 都依赖它；`test_llm_breaker.py` 是**无条件 import**，干净克隆会直接 ImportError。即：**当前 "27/27 offline" 依赖一个未入库文件**。
- **隔离建议（按优先级）**：
  1. **立即**：把 `excel2mysql/llm_breaker.py` 提交进 excel2mysql 仓库（或在 agent-plugins 内 vendoring 一份，`orchestrator/llm.py` 优先本地）；`test_llm_breaker.py` 改成 `try import → skipTest`，让干净克隆能跑。
  2. **短期**：在 agent-plugins `README.md`「配置」表 + `requirements.txt` 明确"依赖 excel2mysql ≥ commit hash"；记录兼容的 excel2mysql 提交号（如 "requires excel2mysql@22101ae"）。
  3. **中期**：把 `excel2mysql` 需要共享的最小面（`_call_llm` / `LLM_CONFIG` / `llm_breaker` / `MYSQL_*` 读取）抽成独立包（如 `e2m-core`）或 HTTP 服务，agent-plugins 只依赖包/服务，不再 `sys.path` 注入兄弟目录；这也是 `ARCHITECTURE-REVIEW.md:299` "自研主线、Dify 降为实验台"落地时的必要前置。
  4. **边界守门**：CI 加两条断言——`import excel2mysql` 的模块清单白名单、`git -C ../excel2mysql status --porcelain` 必须干净（防止再次依赖未提交文件）。

---

## 6. P0 / P1 / P2 排序

> 定级口径：P0 = 会让"可继续扩充的工程基线"失真/不可复现，或现役代码有新缺陷且会持续制造污染；P1 = 文档/工程边界会误导验收与后续开发，需本迭代修；P2 = 体验/卫生/可维护性债务，可排期。

### P0（4 条）

| # | 问题 | 证据 | 建议修法 |
|---|---|---|---|
| P0-1 | **`plugins/kb/plugin.py` 的 `KBStore()` 从不 `close()`**，每请求泄漏 SQLite 连接（长驻服务句柄/WAL 增长；同时是测试残留的直接制造者） | `plugin.py:190`（status，临时对象）、`:211`（ingest，失败早退不关）、`:238`（search，空命/异常早退不关）；`KBStore.close()` 在 `kbcore/kbstore.py:133` 已有但无人调用 | 三处改 `try/finally`/`contextlib.closing` |
| P0-2 | **测试 fixture 清理静默失败 + 残留持续再生**：298 目录 / ≈24.6 MB，其中 58 个今天新生成 | 2.1/2.2/2.3 表与复现实验；`rmtree(ignore_errors=True)` + 连接未关 | fixture `addCleanup` 顺序修正 + 去掉 `ignore_errors`；同批改 6 个 fixture |
| P0-3 | **跨仓库依赖未入版本库 → "27/27 基线"不可从提交复现** | `excel2mysql` `git status` = `?? llm_breaker.py`、`git log --all -- llm_breaker.py` 空；`orchestrator/llm.py:74`、`orchestrator/tests/test_llm_breaker.py:26` | 提交该文件 + 测试 `skipTest` 兜底 + 记录依赖 commit |
| P0-4 | **README 核心验收数字批量失真**，继续用文档数字做验收会误判 | D-01/02/03/05/06：guard 29/35、router 24/26、metrics 46/55、模板 5/8、套件 7/38 | 一次性把数字改为"由 `run_all_tests.py --json` 生成"或改成不写死数量 |

### P1（8 条）

| # | 问题 | 证据 |
|---|---|---|
| P1-1 | 平台文档自相矛盾：`KNOWLEDGE_CACHE.md` 三层含 0.82 模糊匹配 vs 代码 `exact/syn/sqlfp`、`MATCHING_STRATEGY.md` 已声明删除模糊 | D-17；`qcache.py:369/379/394`；`KNOWLEDGE_CACHE.md:17-62` vs `MATCHING_STRATEGY.md:1,48-60,115` |
| P1-2 | `ROLES_AND_DASHBOARD.md` 整体过期（无登录/前端切身份、`/api/role?user=`、页面矩阵缺 kb/monitor、看板模块数不符） | D-10/11/12/13/14 |
| P1-3 | `platform_app/README.md` 边界过期（待确认队列在内存/重启丢失）与 11-21 已落库的 `confirm_task` 矛盾 | D-15；`gate.py:24-40`、`server.py:49` |
| P1-4 | 前端零自动化回归：48 KB/906 行/7 script 块单文件，`run_tests.bat` 只跑 Python；`node --check` 仅 `team/FINAL_ACCEPTANCE.md:106` 手工动作 | 3.1/3.5；`run_tests.bat:22` |
| P1-5 | 双路线冗余资产未收口：`mysql-seed/` 0 引用且与 ChatBI seed 94.8% 重复；prompt 8 版 2 个字节重复；`ChatBI-Dify.git-backup` 过期快照 | 1.2/1.3/1.5 |
| P1-6 | 根目录两张"一图看懂"数字过期且夸大（残留 85→125、套件 25/17→35/38、export 插件不存在、Token 双鉴权和限流表述） | D-08/27/28；`仓库结构图.html:155-157,180-184`；`架构业务图:198,204,252` |
| P1-7 | HARVEST 原因码三处不一致 + 死字典：文档 9 种、`HARVEST_SKIP` 9 键含 `duplicate`、代码实际会出 `semantic_suspect`、前端 `mean` 10 项缺 `duplicate`；`duplicate` 永不出现在监控 | D-18；`server.py:875-885,941,951-952`；`store.py:1031`；`index.html:864-868` |
| P1-8 | monorepo 边界未固化：单向外挂依赖（86 refs / `sys.path` 注入 / 共 venv / 直读 `.env`），基础侧 README 0 提及，无版本 pin | 5.3；`excel2mysql/README.md` 0 命中；`plugins/dml/plugin.py:10-14`、`orchestrator/llm.py:72-74` |

### P2（8 条）

| # | 问题 | 证据 |
|---|---|---|
| P2-1 | `esc()` 不转义 `'`；6 处未转义 ID 直接拼进单引号 `onclick`（当前依赖 ID 格式约定才安全） | 3.2；`index.html:363-364,558,561,650,651,800,834` |
| P2-2 | 无 CSP / X-Frame-Options / X-Content-Type-Options | `server.py:_send_json/_send_html` |
| P2-3 | 前端 `promote/saveQuery` 硬编码 `db:"excel_import"`，与库选择器 `dbSel` 不一致 | `index.html:774,843` vs `:528-543` |
| P2-4 | 前端 8 个后端入口零消费（traces/pending/audit/failures/intents/lookup/POST saved//quick），与"看板含失败原因/意图热点"文档矛盾 | 3.3；D-13 |
| P2-5 | 死代码：`INDEX_HTML` 常量、`HARVEST_SKIP` 字典、`platform_app/analysis.py` 兼容层、`stats_report.py` 无入口 | 1.4 |
| P2-6 | `frontend-redesign/` 未归档，双份完整 UI 并存（易改错文件） | 1.1 |
| P2-7 | `.gitignore` 宽通配 `tmp*` 有误伤风险（会匹配任何以 `tmp` 开头的真实目录，如 `tmpl/`、`tmp_notes/`）；注释"目录内只有 kb.sqlite 等"与 `t.db`/`kb_fake.sqlite`/`empty_kb.sqlite` 实际不符；`results/audit/` 未处理（当前唯一 `??`） | `.gitignore:37,39,41-47`；`git status --porcelain` |
| P2-8 | 工作区根无 git：7 份根架构/方案 `.md` + 2 张 HTML 图 + `.workbuddy/` 均无版本历史；根目录混放个人简历材料；双路线侧仓工作区不干净（ChatBI `M demo_server.py`、`?? .bak`；excel2mysql `M README.md`、`M excel2mysql.py`、`?? llm_breaker.py`） | `Test-Path E:\dify实战\.git` = False；`git -C` 三仓 status；根目录文件清单 |

### 附录：本次只读审查的操作边界（供验收复核）

- 已执行：文件读取、`git grep`/`git log`/`git status`/`git check-ignore`、文件计数与体积统计、Python AST/`difflib`/`hashlib` 静态分析、一组**系统临时目录内**的 SQLite 清理机制实验（已自行清理，未触碰仓库文件）。
- 未执行：未启动任何服务（8800/8801/8900）、未全量重跑测试、未调用 LLM、未删除/移动/改名任何文件、未读取任何 `.env` 值。
- 本报告为本次审查**唯一新增文件**。

---

**只读审查，未改动任何源码/数据。**
