# 01 · 插件契约层 / 调度层审查报告

| 项 | 内容 |
|---|---|
| 任务 | 共享任务 task-1（审查插件契约/调度层耦合与扩展性） |
| 审查人 | contract-arch（受严格验收经理 lead 指派） |
| 时间 | 2026-11-21（Asia/Shanghai） |
| 代码基线 | `E:\dify实战\agent-plugins` 当前工作区（HEAD `f130d2f`），`git status` 仅 `?? results/audit/` |
| 审查方式 | **只读源码 + 离线命令实测**；未启动平台服务（8800 空闲留给 QA）；未调用任何 LLM |
| 已跑套件 | `python run_all_tests.py --only orchestrator.tests` → **6 套件 / 73 用例全部通过**（registry 5、router 26、dispatch 10、llm_breaker 14、degraded 5、agent_loop 13）。按纪律未重复 27/27、35/35 全量长跑 |
| 解释器 | `E:\dify实战\excel2mysql\.venv\Scripts\python.exe`，`PYTHONIOENCODING=utf-8` |
| 密钥纪律 | 仅读取 `.env` 的**键名**（`NL2S_DB_USER` / `NL2S_DB_PASSWORD` / `PLATFORM_DEFAULT_PASSWORD`），未读取/输出任何值 |

---

## 0. 总体结论

**契约层已经从"两个插件的薄协议"退化为"四个插件各写一份实现、契约文档落后于代码"的状态。**

实测事实（命令与输出见各条）：

1. **契约文档 v1 只定义 2 个插件（e2s/nl2s），实际有 4 个（e2s/nl2s/dml/kb）**：`contract/plugin_protocol.md:3`、`:8-16`、`:114`、`:126-138` 全按 2 插件写；dml 的 `object` 参数类型、`options` 字段、`KB_UNAVAILABLE`/`LLM_UNAVAILABLE` 等 6 个错误码在契约里**没有任何定义**。
2. **契约第 5 节 CLI 被 3/4 个插件违反**：`pluginlib/cli.py:29,31` 未捕获参数读取异常，实测 `kb`/`dml` 传 `run --params`（缺值）或 `--params-file`（文件不存在）会打印 **Python traceback、退出码 1、stdout 无信封**，而 e2s 自定义外壳返回合法信封 + 退出码 2。四份 CLI 外壳并存。
3. **契约第 8 节"manifest 注入 < 300 token"已被第 4 个插件打破**：实测 `orchestrator.main --check` → `tier=name_only, est_tokens=331, within_budget=false`；而 `name_only` 已是 `TIERS` 最后一档，**没有更瘦的档位**，同时 4 个 tool 的 `description` 全部为空字符串（模型只能靠名字选插件）。对照：2 插件 158 token（与 README 一致）、3 插件 243、4 插件 331。
4. **调度层直接读插件源码**：`orchestrator/main.py:149` `from plugins.nl2s import metrics`，违反契约 `:4` "主 LLM 只读 manifest.json，永远不读插件源码"。实测 `main.known_dbs()` 后 `plugins.nl2s.metrics` 出现在 `sys.modules`。
5. **`ctx` 契约只在 inproc 模式成立**：子进程分发 `dispatch.py:237-238` 只传 params，`pluginlib/cli.py:48` 调 `run_func(params)`，插件拿到的是 `guarded` 补的空 `{}`（`pluginlib/validate.py:76-77`）。`ctx.timeout_s/dry_run/catalog_dir/data_dir/trace` 在默认子进程模式下全部失效；契约里没有的 `ctx["deadline"]`（`dispatch.py:176-177`）传了但**没有任何插件消费**。
6. **参数校验有两套且口径不同**：`pluginlib/validate.py:22-71` vs `router.py:362-401`。实测 `db=123`：pluginlib 判 `BAD_PARAMS`，router 强转为 `"123"` 成功——CLI 与 orchestrator 两条入口行为不一致。
7. **第 4 个插件（kb）在调度层有功能洞**：`agent_loop.observation` 只认 `rows/columns`（实测 kb 信封 → `row_count=0, rows=[]`），`router._shrink` 只缩 `rows/records/result/data`（实测 40 条 `hits` 原样保留），`main.py:389` 分析、`render.py:76` 直渲染都只对 nl2s。
8. **"零改动"宣称不成立**：新增 kb 实际要动平台层至少 3 个文件（`rbac.py:13-16`、`gate.py:44-49`、`server.py:172-219` 等），且调度层仍有上述 3 处未适配；换 harness 虽"插件不用改"（已验证插件不 import orchestrator），但契约里没写 6 条新 harness 必须遵守的隐式约定。

严重度分布：**P0 × 4、P1 × 6、P2 × 6**（见第 5 节）。

---

## 1. 契约违背清单

条款引用均为 `contract/plugin_protocol.md` 行号；实现路径均相对 `agent-plugins/`。

### 1.1 信封 / 退出码 / CLI（契约 §4、§5）

| 编号 | 契约条款 | 实现位置 | 现象 | 复现命令 | 实测输出（摘要） |
|---|---|---|---|---|---|
| C-01 | §5 "stdout 只输出一行合法 JSON（结果信封）；退出码 0/2/3" | `pluginlib/cli.py:28-37`（`:29` 直接下标、`:31` 直接 open） | 参数形式错误时**未捕获异常**，stdout 无信封，退出码 1，traceback 打到 stderr；`kb/dml/nl2s`（3/4 插件）均走此路径 | `$PY -m plugins.kb.cli run --params`；`$PY -m plugins.dml.cli run --params`；`$PY -m plugins.nl2s.cli run --params`；`$PY -m plugins.kb.cli run --params-file Z:\no_such.json` | `IndexError: list index out of range`（kb/dml/nl2s 均复现）/ `FileNotFoundError`（kb），`exit=1`，无 JSON |
| C-02 | §5 同上（对照实现） | `plugins/e2s/cli.py:61-80,100-121` | e2s 自定义外壳对同样输入返回合法信封 + `exit=2`；说明契约可达，是 `pluginlib` 实现失守 | `$PY -m plugins.e2s.cli run --params` | `{"ok": false, "error": {"code": "BAD_PARAMS", ...}}`，`exit=2` |
| C-03 | §5 "两个插件的命令行必须完全一致" | `plugins/e2s/cli.py`（自写）、`plugins/nl2s/cli.py:20-25`+`compat.py:16-17`、`plugins/dml/cli.py:11-16`、`plugins/kb/cli.py:27-32` | **3 套 CLI 外壳**：e2s 自写 125 行；nl2s 经 compat 转 pluginlib；dml/kb 直接用 pluginlib | `Get-ChildItem plugins/*/cli.py` + 三份实现对照 | 行为差异见 C-01/C-02；`describe` 四插件均 1 行 JSON/exit 0（这个 OK） |
| C-04 | §4 信封必须含 `meta.{elapsed_ms,plugin,version}` | `pluginlib/cli.py:42-45` | JSON 解析失败的信封 `meta` **只有 plugin**，缺 `elapsed_ms`/`version`；下游 `summary_messages` 取 `meta.elapsed_ms` 得 None | `$PY -m plugins.kb.cli run --params '{bad json'` | `{"ok": false, ..., "meta": {"plugin": "kb"}}`，`exit=2` |
| C-05 | §4 失败信封结构（`meta` 三元组） | `orchestrator/dispatch.py:69-75` | 分发层合成信封 `version:"?"`，与契约"version 1.0.0"不符；`dispatch.py:220-221`/`:300-301` 又追加 `orchestrator_proc_ms`/`orchestrator_inproc`/`orchestrator_exit_code` 等**契约外字段** | `$PY -m orchestrator.tests.test_dispatch` 通过，但 `test_fail_envelope_passthrough` 只断言 code/hint | 代码事实：`_synthetic()` 固定 `version:"?"`（`:70`） |
| C-06 | §4 "两个插件必须一致"（信封是唯一实现） | `plugins/e2s/plugin.py:94-105`、`plugins/nl2s/plugin.py:449-463`、`plugins/kb/plugin.py:265-268`、`plugins/dml/plugin.py`（用 pluginlib） | **4 份信封构造**：dml 用 `pluginlib.envelope`；e2s/nl2s/kb 各自写 `_ok/_fail`。且 e2s `:100-101`、nl2s `:460` 仍保留"未登记错误码→静默改写 INTERNAL"，而 `pluginlib/envelope.py:36-39` 的注释明确说这个 bug 已修、错误码不能被无声替换 | 见第 1.4 节错误码实测 | `LLM_UNAVAILABLE`/`KB_UNAVAILABLE` 被 nl2s/e2s 改写为 `INTERNAL`（代码事实） |
| C-07 | §5 退出码语义 | `orchestrator/dispatch.py:281-302` | 分发层解析 stdout 信封后**不与退出码交叉校验**：插件 `ok:true` 但 exit=3 仍被当成功；`_parse_envelope` 只要求 `"ok"` 键存在（`:78-91`） | 代码事实（未构造假插件）；`test_dispatch` 无此用例 | `info["exit_code"]` 只记录不判定 |
| C-08 | §8 "主 LLM 一次完整调度只允许两跳" / `orchestrator/README.md:38` "LLM 跳数恒为 1 或 2" | `orchestrator/agent_loop.py:18,51,148,219`；`main.py:34` | 工具循环最多 `MAX_STEPS=3` 次决策 + 1 次总结 = **4 次 LLM**；`MAX_LLM_HOPS=2` 是死常量（全仓库无引用）；默认 `ORCH_AGENT_LOOP` 关闭（`:69-72`），文档未标注"两条链路跳数不同" | `grep -rn "MAX_LLM_HOPS" orchestrator/` → 仅 `main.py:34` | 契约/README 与实际可配置行为冲突 |

### 1.2 `ctx` 字段（契约 §3）

| 编号 | 契约条款 | 实现位置 | 现象 | 复现/证据 | 实测输出 |
|---|---|---|---|---|---|
| C-09 | §3 `run(params, ctx)`，ctx 含 `data_dir/catalog_dir/timeout_s/dry_run/trace` | `dispatch.py:237-238`（子进程只传 params）、`pluginlib/cli.py:48`（`run_func(params)`）、`pluginlib/validate.py:76-77`（ctx 默认 `{}`） | **默认子进程模式下 ctx 为空**：`--timeout 30` 不影响插件内部（nl2s/kb 读不到 `ctx.timeout_s`，回退 120s）；`--dry-run` 时 dispatch 直接短路不调插件（`dispatch.py:246-249`），`ctx.dry_run` 永远传不到；`ctx.trace` 在 e2s 里恒为空操作 | 静态证据 + `grep -n "ctx.get" plugins/*/plugin.py` | 只有 inproc 模式（`dispatch.py:174-178`）构造完整 ctx |
| C-10 | §3 ctx 只有 5 个字段 | `dispatch.py:174-178` | inproc 额外塞入 `"deadline"` 并在 docstring 要求"插件必须自己看 `ctx[\"deadline\"]`"，但 `grep -rn "deadline" plugins/` 只命中注释，**无任何插件消费**；契约里也没有这个字段 | `grep -rn "ctx\[\"deadline\"\]\|ctx.get(\"deadline\")" plugins/` → 0 命中 | 未文档化的死字段 |
| C-11 | §3 ctx.data_dir | 无插件读取 | `grep -n "ctx.get" plugins/*/plugin.py` 实测只消费 `trace`(e2s)、`catalog_dir`(e2s/nl2s)、`timeout_s`(nl2s/kb)、`dry_run`(nl2s/e2s)；`data_dir` 无人读 | 同上 grep | 契约字段 1/5 为空转 |
| C-12 | 配置口径（README.md:70、docs/接入新库.md:147）`CATALOG_DIR` 环境变量可覆盖 catalog | `orchestrator/paths.py:11`（硬编码）vs `plugins/nl2s/plugin.py:45-46`（读 env） | 设 `CATALOG_DIR=C:\tmp\custom_catalog_probe`：nl2s 认，orchestrator 不认；inproc 分发把 `paths.CATALOG_DIR` 塞进 ctx（`dispatch.py:174`）**反向覆盖**插件自己的 env → CLI 与 inproc 读不同 catalog | `$env:CATALOG_DIR="C:\tmp\custom_catalog_probe"; $PY -c "...paths.CATALOG_DIR / nlp.DEFAULT_CATALOG_DIR..."` | `orchestrator.paths.CATALOG_DIR = E:\...\data\catalog`；`nl2s.DEFAULT_CATALOG_DIR = C:\tmp\custom_catalog_probe` |

### 1.3 manifest（契约 §2）

| 编号 | 契约条款 | 实现位置 | 现象 | 复现命令 | 实测输出 |
|---|---|---|---|---|---|
| C-13 | §2 硬约束 `summary≤60 / when_to_use≤40 / when_not_to_use≤40` | `plugins/e2s/manifest.json:6`、`plugins/kb/manifest.json:5,6`；`registry.py:19`（只 warn，`:80-83`） | 3 处超限；契约说"硬约束"，实现只打 warning，不影响加载/tools | `$PY -c "from orchestrator import registry; ..."`（脚本见附录 A.4） | `WARN e2s | when_not_to_use 长度 94 超契约上限 40 字`；`WARN kb | when_to_use 长度 107`；`WARN kb | when_not_to_use 长度 49` |
| C-14 | §2 "manifest 里绝对不放…业务规则" | `plugins/dml/manifest.json:9-11,14-21`、`plugins/nl2s`/`e2s`/`kb` 的 `mode` 语义 | dml manifest 直接放模板清单与参数模式（`options`: `order_ship(order_id,to_status,expect_status)`…）、`safety` 业务规则块；且 `options`/`choices` **不是契约字段**，却由 `router.py:186-188` 消费 | 见 C-16 | `dml ... options=True`（附录 A.4） |
| C-15 | §2 manifest 是 tool schema 唯一来源 | `router.py:72-80`（`_param_schema`）、`router.py:131-133`（name_only 分支） | 同一份 manifest 在不同瘦身档生成**不同 schema**：dml `params` 声明 `type:"object"`，full 档被改成 `"string"`（`:74`），name_only 档又原样输出 `"object"` | `build_tools(ms, budget=100000)` vs `budget=300` | full: `dml params.params -> {"type":"string","description":"模板参数…"}`；name_only: `{"type":"object"}` |
| C-16 | §2 "主 LLM 的 tool schema 直接由 manifest 生成" | `router.py:83-104`（不放 examples）、`router.py:186-188`（options 只进文本 prompt）、`router.py:458-473`（降级 prompt 连 options 都没有） | 三条"manifest→prompt"投影内容不一致：原生 tools（无 options）、decision_messages（有 options）、JSON 降级（无 options）。实测 `order_ship` 出现在决策文本 prompt，不出现在降级 prompt | `$PY -c "...decision_messages/_json_fallback 比对..."` | `options 出现在降级 prompt 里: False`；`order_ship 出现在决策文本 prompt 里: True` |
| C-17 | §2 示例含 `returns`/`examples`（registry 却只校验 4 键） | `registry.py:16`（`REQUIRED=("name","version","summary","params")`）、`plugins/kb/manifest.json`（无 `returns`/`examples`） | kb manifest 缺 `returns`/`examples` 也能加载；契约未强制、registry 未校验 → "returns 是 data 字段说明"这一契约意图失效（调度层也就无法按 returns 做通用投影，见 P1-4） | `$PY -m orchestrator.main --check` | kb 正常出现在 plugins 列表 |

### 1.4 错误码（契约 §4 错误码总表）

| 编号 | 契约条款 | 实现位置 | 现象 | 复现命令 | 实测输出 |
|---|---|---|---|---|---|
| C-18 | §4 错误码总表是唯一登记处 | 见下枚举 | 实际发出 16 个码：`PATH_NOT_ALLOWED/BUSY/TEMPLATE_UNSAFE/AFFECTED_MISMATCH` 已登记 `pluginlib.envelope.ERRORS` 但**契约表没有**；`KB_UNAVAILABLE`/`LLM_UNAVAILABLE` **两处都未登记**；另有 `PLUGIN_UNAVAILABLE`(main.py:280)、`UNKNOWN_TOOL`(agent_loop.py:179)、`PREVIEW_FAILED`(server.py:132) 三个契约外码 | 附录 A.5 脚本 | 16 码枚举输出（含"未登记"标记） |
| C-19 | `pluginlib/envelope.py:36-39` "错误码是接口契约的一部分，不能被无声替换" | `plugins/e2s/plugin.py:98-101`、`plugins/nl2s/plugin.py:455-463`（`:460`） | 两个插件仍把未登记码**静默改写为 INTERNAL**：nl2s 熔断分支 `fail("LLM_UNAVAILABLE")` 经 `_fail` 变成 INTERNAL；kb `KB_UNAVAILABLE` 走 pluginlib 反而保留真码 → **同一类失败在不同插件表现不同** | `grep -n "LLM_UNAVAILABLE" plugins/nl2s/plugin.py`（`:270`）；对照 `kb/plugin.py:205,242` | 代码事实；`router.handle_failure` 因此拿不到真因 |

### 1.5 职责边界（契约 §6）

| 编号 | 契约条款 | 实现位置 | 现象 | 证据 |
|---|---|---|---|---|
| C-20 | §6 "nl2s 不许解析 Excel；e2s 不许生成 SQL；两边不许复制清洗逻辑" | 契约 §6 只列 e2s/nl2s | 新增 dml/kb 后契约未更新；kb 导入 md/txt/csv（不在契约任何表格里）；dml 直接写库（契约 §9 安全红线只写 SELECT/白名单；dml 用模板机制绕过，契约未定义） | `contract:126-138`、`contract:184-190`；`plugins/kb/manifest.json`、`plugins/dml/README.md` |

---

## 2. 冗余清单

判定口径：同一职责出现 ≥2 份实现，给出**保留哪份 / 删哪份**。

| 编号 | 重复逻辑 | 实现 A | 实现 B / C | 证据 | 结论：保留 / 删除 |
|---|---|---|---|---|---|
| R-01 | CLI 外壳（run/describe/读参/退出码） | `pluginlib/cli.py:7-54`（唯一实现） | ①`plugins/e2s/cli.py:40-121` 整套自写；②`plugins/nl2s/cli.py:20-25` 只是转 `compat.make_cli`；③`dml/kb` 直接 `make_cli` | 4 个 cli.py 共 210 行；e2s 注释 `:14-18` 声称"make_cli 把 BAD_PARAMS 报成 3"，但 `pluginlib/cli.py:50-54` **已修**（实测 kb/dml BAD_PARAMS→exit2） | **保留 pluginlib/cli.py**（并补 C-01 异常兜底、C-04 meta 三元组）；**删除 e2s 自写外壳**（e2s 只需在 pluginlib 上补 `--params-file` 错误处理即可覆盖 e2s 的差异化需求） |
| R-02 | 返回信封构造（ok/fail/meta/timed） | `pluginlib/envelope.py:26-62` | `plugins/e2s/plugin.py:87-105`、`plugins/nl2s/plugin.py:449-463`、`plugins/kb/plugin.py:265-268`（各自 `_ok/_fail/_meta`） | 4 份实现；kb 的 `_ok` 复制了 `envelope.ok` 的 3 个字段 | **保留 `pluginlib.envelope`**；三个插件的 `_ok/_fail` 改为直接调用（nl2s/e2s 的"静默改 INTERNAL"逻辑删除） |
| R-03 | 参数校验 | `pluginlib/validate.py:22-71` | `orchestrator/router.py:362-401` `_coerce_params`；`plugins/dml/executor.py:60-100`（模板参数二次校验，业务必要，可保留） | 实测口径差异：`db=123` → pluginlib `BAD_PARAMS` vs router 强转成功；未知参数 → pluginlib 静默丢 vs router 记 problem | **保留 pluginlib.validate**（加 `coerce` 开关给 LLM 脏输出用）；**删除 router._coerce_params 的类型/必填逻辑**，改为 `validate_params(manifest, raw, coerce=True)` |
| R-04 | manifest 加载与字段校验 | `pluginlib/validate.py:12-19`（4 键存在性） | `orchestrator/registry.py:22-24,56-84`（utf-8-sig + 4 键 + 长度 warning + `!dir` 容错）；`plugins/dml/plugin.py:22` 裸 `json.load`（完全绕过契约校验） | dml 的 MANIFEST 不经过 pluginlib（无 4 键校验）；registry 与 pluginlib 的校验字段集不同 | **保留 pluginlib.validate.load_manifest**（契约实现），registry 只在其上加"坏 manifest 不抛 + 长度警告"的容错层；dml 改用 `load_manifest` |
| R-05 | 路径推导 / `sys.path` 引导 | `orchestrator/paths.py:6-15` | e2s `_paths.py:14-39`、kb `_paths.py:10-25`、nl2s 8 处 `_AGENT_ROOT=`（`plugin.py:43`、`db.py:18`、`metrics.py:32`、`faq.py:42`、`faq_import.py:26`、`semantics_lint.py:25`）、platform `auth.py:38`/`server.py:28`/`transcript.py:24`、api-gateway `gateway.py:41`、stock-flow `db.py:7`、tests 多处 | 实测 **31 个 .py 文件**各自 `dirname(dirname(...))` 推导包根；`paths.py:2` 却宣称"其它模块不许再手写路径"；`paths.RUNS_DIR:12`/`ensure_import_path:18` 无引用（死代码） | **保留**一份共享实现，建议下沉到 `pluginlib/paths.py`（插件可独立跑 + harness 共用）；删除各插件 `_paths.py` 里重复的 AGENT_ROOT/上级目录推导与 `fix_stdio`/`read_env_value` 的两份拷贝（e2s/kb 各一份） |
| R-06 | 已知库清单 `known_dbs` | `orchestrator/main.py:139-160` | `platform_app/server.py:347-365`（`_known_dbs`，逻辑近似重复）；`plugins/nl2s/metrics.py:59-70`（list_dbs 语义层清单） | 两处都做 `metrics.list_dbs() ∪ catalog 子目录`；main 那份还 `import plugins.nl2s` | **保留** orchestrator 一份（纯文件实现，见 P0-2），platform 调用它；**删除 server._known_dbs 的重复实现** |
| R-07 | "是否需要分析"判定 | `orchestrator/render.py:30-35,98-104`（34 个 marker） | `orchestrator/analysis.py:75-81`（16 个 marker，另一份列表） | 两份 marker 不同：render 有"看不懂/意味着/结论"等，analysis 无；`server.py:642` 用 analysis 版，`main.py:383` 用 render 版 | **保留 render.ANALYSIS_MARKERS 一处**（导出给 analysis 用）；删除 analysis.needs_analysis 的重复列表 |
| R-08 | 库名回退（LLM 臆造 `order_db` → 默认库） | `main.py:287-295`（循环执行前） | `main.py:324-331`（单跳执行前）、`platform_app/server.py:712-726`（平台层再一份） | 三处同逻辑、三种阈值：main 循环用 `allowed_dbs or dbs`，单跳用 `allowed_dbs`（None 时不回退），server 用 `picked_db or DEFAULT_DB` | **保留一处**（建议放 dispatch 入口/`_dispatch_once`），删除 main 的两份内联与 server 的一份 |
| R-09 | 分发入口 | `main.handle` 内 `dispatch.run`（`main.py:362,471`） | `platform_app/server.py:115,126,1082` 直接 `odispatch.run`（绕过 main）；`dispatch` 内又分 subprocess/inproc 两条 | 分发调用点 3 处，inproc/subprocess 两套 ctx/meta/超时语义（见 C-09/C-05） | **保留 `main.handle` 作为唯一编排入口**，server 的预演/确认路径抽成 `dispatch.run_probe()` 公开函数；**两套分发保留但收敛 ctx/meta 契约**（否则"测的和跑的同一条路"名存实亡） |
| R-10 | LLM 熔断器 | `excel2mysql/llm_breaker.py`（共享模块，三态） | `orchestrator/llm.py:61-79` + `:256-340` 本地兜底实现（~80 行，语义等价旧实现） | `llm.py:53-57` 注释说明必须共享；本地兜底永远只在线共享模块 import 失败时用 | **保留共享 `llm_breaker`**；本地兜底可保留但应删到最小（或改为 `excel2mysql` 不可用时直接报错），避免两套熔断状态在故障时行为不同 |
| R-11 | LLM 文本调用 | `llm.py:453-473`（优先 `core._call_llm`，失败回落本模块 `chat`） | `llm.py:402-450`（自建 HTTP + 重试） | 一次文本总结有 2 条实现路径，usage 在 core 路径下为 `{}`（`:465`）→ 成本记账在 `via=core._call_llm` 时缺失 | **保留 `llm.chat` 作为唯一实现**（带 usage），`core._call_llm` 路径删除或只在无法构造 tools 时用；否则 `_merge_usage` 会少算 hop2 成本 |
| R-12 | `guarded` 契约包装 | `pluginlib/validate.py:74-98`（默认只留一行 stderr） | `plugins/nl2s/compat.py:19-36`（老实现：`traceback.print_exc()`，注释"老版本 pluginlib 没有 guarded 时自行兜底"） | pluginlib 已有 `guarded`（实测 4 插件均可用），compat 的 fallback 是**死回退**，且行为相反（总是打全栈、含绝对路径） | **删除 compat.py:19-36 的 fallback**，直接 `from pluginlib.validate import guarded` |
| R-13 | `registry` 公开 API | `discover()`/`load()`（生产使用） | `manifests()`/`get()`（仅 tests：`test_router.py:15`、`test_agent_loop.py:27`、`test_registry.py:26,54-55`） | 4 个函数 3 套重复遍历（`registry.py:134-157`）；`main._find_record` 每次调用再扫一遍目录（`main.py:93-98`，一次 handle 内 2~3 次扫描） | **保留** `discover()`+`load()`；`manifests()/get()` 标记为测试便利或删除；`_find_record` 改为从已加载的 records 映射查 |

---

## 3. 耦合清单

### 3.1 orchestrator 对具体插件名 / 参数 / 返回字段的硬编码（grep 证据）

```
grep -rn "nl2s\|e2s\|dml\|kb" orchestrator/*.py
```

| 编号 | 耦合点 | 位置 | 硬编码内容 | 影响 |
|---|---|---|---|---|
| K-01 | **orchestrator 直接 import 插件源码** | `main.py:149` `from plugins.nl2s import metrics as metricmod` | 读 nl2s 的 `list_dbs()` 来算可用库 | 违反契约 `:4`；删/换 nl2s 后 `handle()` 在决策前就被 import 约束（虽然 `try/except pass` 吞掉，但 known_dbs 静默降级）；新 harness 也得复制这段 |
| K-02 | 插件名 → 行为分支 | `main.py:287`（循环库回退 `if name in ("nl2s","dml")`）、`main.py:324`（单跳库回退）、`main.py:389`（分析只对 nl2s）、`render.py:76`（直渲染 `plugin != "nl2s"`） | 4 处 plugin-name 白名单 | 新插件默认拿不到：库名回退、直渲染、分析解读 |
| K-03 | 返回字段硬编码（nl2s 的 data schema） | `router.py:30-37`（`SUMMARY_STRIP_KEYS` 含 `table_used/join_hints/repairs/faq_layer/...`）、`agent_loop.py:91-102`（只读 `rows/columns/row_count/sql/metric_name/metric_unit/path`）、`render.py:109-132`（`data.rows/columns/sql`）、`analysis.py:57-72`（`columns/rows/sql`） | 5 处按 nl2s 的 data 字段写死 | 实测 kb 信封进入循环 → 模型看不到任何检索内容（`row_count=0, rows=[]`）；`_shrink` 不缩 kb 的 `hits`（40 条原样） |
| K-04 | 规则路由的业务词表/状态机/模板名 | `route.py:47-76`（订单/客户/商品…实体词、导入/写动词）、`route.py:79-92`（`_STATUS`/`_LEVEL` 业务枚举映射）、`route.py:98-104`（能力回答写死三类事）、`route.py:180/185/195/201`（插件名判断）、`route.py:219/229/240/252`（dml 模板名 + 参数键） | **业务规则直接写在编排层** | 与 `orchestrator/README.md:128` "不含任何表名、字段名、业务规则"、`orchestrator/__init__.py:5` 直接冲突；换业务（如售后库）规则路由全部失效且无人报错 |
| K-05 | 插件发现之外的"目录名=包名"假设 | `dispatch.py:99-113`（`package_root` 按 record.dir 推）、`dispatch.py:237`（`python -m plugins.<dir_name>.cli`）、`registry.py:66-67`（name≠dir 只 warning） | manifest.name 与目录名可不同，但分发用目录名 | 契约未定义 name↔dir 映射；替换插件时改目录名会静默换调用目标 |
| K-06 | 工具编排对插件拓扑的假设 | `main.py:104-118`（多步问句启发式"先…再/分别/对比"）、`route.py:292-314`（`split_intents` 连接词） | 假设"多意图=多插件串行" | 与插件数量/种类无关但绑定业务表达法；新增插件（如 kb+query 混合）没有对应的多意图路由 |
| K-07 | planner/总结层剥离 nl2s 诊断字段 | `router.py:30-37`（注释点名 nl2s 字段名，如 `faq_layer/empty_repair/metric_dims`） | 白名单式剥离 | 新插件字段会原样进总结 prompt（kb 的 `hits` 全文），token/PII 风险（`_shrink` 未覆盖） |

### 3.2 插件对 orchestrator / 平台 / 外部项目的隐式依赖

```
grep -rn "from orchestrator\|import orchestrator\|from platform_app\|import platform_app" plugins/
→ 0 命中（插件不依赖 orchestrator/platform，这是契约做对的部分）
```

| 编号 | 依赖方 | 被依赖 | 位置 | 说明 |
|---|---|---|---|---|
| K-08 | e2s / nl2s / dml | `excel2mysql` 核心模块（同级目录，外部项目） | `plugins/e2s/_paths.py:87-112`、`plugins/nl2s/db.py:28-41`、`plugins/dml/plugin.py:10-18` | 契约 §1 只要求 manifest/plugin.py/cli.py，未声明"插件可依赖外部项目核心"；换机器/把 agent-plugins 独立出去时 3 个插件全挂 |
| K-09 | e2s / nl2s / dml / kb | `pluginlib`（catalog/契约实现） | e2s `_paths.py:23-28`、nl2s `compat.py:8-17`、dml `cli.py:6-11`、kb `_paths.py:20-22` | 契约说"只依赖 manifest + 信封协议"，实际所有插件都依赖 `pluginlib` 的具体模块名与 `guarded` 行为；契约没有把 pluginlib 列为可依赖资产 |
| K-10 | 插件 | `agent-plugins/.env`（键名级读取） | e2s `_paths.py:59-84`、kb `_paths.py:39-58`；nl2s `db.py:67-71`、`faq.py:85` | 三处各自实现 `.env` 解析（重复），且插件读 harness 工作区配置 = 隐式环境耦合 |
| K-11 | 插件 | 具体业务库/catalog 约定 | nl2s `metrics.py:32-34`（`data/semantics`）、`selector.py:81-82`（`catalog/<db>/_index.json`）、e2s `catalog.py:621` | catalog 格式是 e2s↔nl2s 的私有交换格式（契约 §7 有定义，但 dml/kb 不参与），dml 自带 `registries/tasks.json` 另一种私有格式 |
| K-12 | orchestrator | 平台/其他项目 | `llm.py:111-125,153-209`（`EXCEL2MYSQL_DIR` + `.env`）、`paths.py:15` | 换 harness 或换机器时 LLM 配置来源是隐式的：`core.LLM_CONFIG` → 回落 `.env` → 回落环境变量（3 层），契约未写 |

### 3.3 反向 / 循环 import

| 编号 | 关系 | 证据 | 结论 |
|---|---|---|---|
| K-13 | **反向依赖：orchestrator → plugins.nl2s** | `main.py:149`；实测 `sys.modules['plugins.nl2s.metrics'] == True`（附录 A.3） | 分层倒置，P0 |
| K-14 | 平台层 → orchestrator 内部实现 | `platform_app/server.py:32-44`（`orch`, `oreg`, `opaths`, `odispatch`, `ollm`），`:109` 用**私有** `orch._find_record`，`:674,736` 用 `orch.handle` | 方向正确（平台是 harness 消费者），但绑私有函数；换 harness 时平台要改 ≥6 处 |
| K-15 | 平台层 → 插件内部实现 | `server.py:194` `from plugins.kb import plugin`；`server.py:355,381,586,927` `from plugins.nl2s import metrics/api/guard`；`selftest_dbs_endpoint.py:31-35` | **平台直接读插件源码**，违反"主 LLM 只读 manifest"的精神；替换 nl2s/kb 会连带改平台 |
| K-16 | orchestrator 内部循环 import | 实测 `import orchestrator.main`、`import orchestrator.route` 无 `partially initialized`/`cannot import` 异常；模块依赖为 `main→{agent_loop,dispatch,registry,router,route,render,analysis}`, `agent_loop→router`, `route→router`, `router→{llm,tokens,paths,pii}`，无环 | 未发现循环 import |
| K-17 | `pluginlib/__init__.py` 回退 import 风险 | `pluginlib/__init__.py:8-11`（`from envelope import ...`） | 用脚本方式运行时按顶层模块名 import，若 cwd 存在同名 `envelope.py/validate.py/cli.py` 会静默绑错模块；P2 隐患 |
| K-18 | manifest 互相点名（插件文档耦合） | `plugins/e2s/manifest.json:6` 提到 `kb`；`plugins/kb/manifest.json:6` 提到 `nl2s/dml/e2s`；`plugins/dml/manifest.json:6` 提到 `nl2s/e2s` | 替换/改名任一插件时，其他 manifest 要同步改；且跨插件说明挤占了 §2 的 40 字预算（C-13） |

---

## 4. 扩展性评估

### 4.1 新增第 4 个插件：以 kb 为实证

**真正的"零改动"部分（实测成立）**：`pluginlib`、`registry.py`、`dispatch.py`、`router.build_tools` 都不需要改——kb 只需提供 `manifest.json + plugin.py + cli.py` 即可被 `--check` 发现（实测 4 插件全部加载，`bad=[]`）。

**但实际仍需改 / 仍不适配的文件与行号：**

| 层 | 文件:行 | 需要改什么 | 是否已改 |
|---|---|---|---|
| 调度·预算 | `orchestrator/router.py:28`（budget 300）、`router.py:55-63`（TIERS 已到最后一档） | 第 4 个插件使 tools token 331>300，且 `name_only` 后无档可退 → 必须提预算或新增更瘦档 | **未改**（实测 `within_budget=false`） |
| 调度·循环 | `orchestrator/agent_loop.py:91-102` | observation 只认 `rows/columns`，kb 的 `hits/refs` 全部丢失（实测 `row_count=0, rows=[]`） | **未改** |
| 调度·总结 | `orchestrator/router.py:262-297`（`_shrink` 只处理 `rows/records/result/data`） | kb `hits` 不截断/不脱敏（实测 40 条原样） | **未改** |
| 调度·直渲染/分析 | `orchestrator/render.py:76`、`main.py:389` | 只对 nl2s 生效，kb 结果永远走 LLM 总结 | **未改**（可接受但未声明） |
| 调度·规则路由 | `orchestrator/route.py:169-209`（pick_plugin）、`:261-289`（fill_params）、`:47-76`（词表） | kb 没有任何规则，**cli 下 kb 永远多花一次 hop1 LLM**；平台另有 `_try_kb_direct` 私有旁路（`server.py:172-219`），两条入口不一致 | **未改**（平台用旁路绕过） |
| 平台·权限 | `platform_app/rbac.py:13-16`（4 个角色显式列插件） | 新增插件必须手工加进 4 个角色列表 | 已改 |
| 平台·闸门 | `platform_app/gate.py:44`（`WRITE_PLUGINS={"dml","e2s","kb"}`）、`:48-49`（`READ_ONLY_MODES`） | 写类插件必须登记，否则不经确认直接落库 | 已改 |
| 平台·直通/确认卡 | `platform_app/server.py:172-219`（`from plugins.kb import plugin`）、`:1100`（`elif p["plugin"]=="kb"` 预演分支） | 平台代码直接 import 新插件 | 已改 |
| 文档 | `README.md:1`（"三个能力插件"）、`README.md:222-230`（职责表仅 e2s/nl2s）、`orchestrator/README.md:76`（"插件数 2"）、`contract/*` | 全部落后于代码 | **未改** |

**实测结论**：新增第 4 个插件**不是零改动**；"零改动"只在 `pluginlib/registry/dispatch` 这一薄层成立。若第 5 个插件继续加，P0-1（预算）会先于功能失效。

### 4.2 替换一个插件（以替换 nl2s 为最小可行替换体）

必须同步修改的文件（行号实测自当前代码）：

| 文件 | 行 | 原因 |
|---|---|---|
| `orchestrator/main.py` | 149（`import plugins.nl2s.metrics`）、287、324（`("nl2s","dml")`）、389（`== "nl2s"`） | 直接依赖插件模块名与插件名 |
| `orchestrator/render.py` | 76 | 直渲染白名单 |
| `orchestrator/router.py` | 30-37 | 总结剥离字段按 nl2s data schema |
| `orchestrator/agent_loop.py` | 90-102 | 观察字段按 nl2s data schema |
| `orchestrator/route.py` | 180、201、207、271-274（nl2s 分支/参数键 `question/max_rows/db`） | 规则路由按插件名与参数键 |
| `platform_app/server.py` | 355、381、586、927（import plugins.nl2s.*）、272-310（SQL 直执行/审计）、437/462/535（决策/审计字段）、767-792（插件名分支） | 平台读插件内部实现 |
| `platform_app/rbac.py` | 13-16 | 角色插件白名单 |
| `platform_app/gate.py` | 44-49 | 写插件/只读模式登记 |
| 测试 | `orchestrator/tests/test_route_rules.py`、`test_agent_loop.py:190`、`platform_app/tests/*` | 断言的插件名/字段 |

**结论**：替换插件需改 **≥8 个文件、30+ 处**，README `:330` "插件契约 / e2s / nl2s / guard / dml 机制 不用动"只对"新增业务库"成立，对"换插件实现"不成立。

### 4.3 换 harness

**成立的部分**：`grep -rn "from orchestrator|import orchestrator" plugins/` → **0 命中**；4 个插件都能独立 `python -m plugins.<x>.cli run --stdin` 跑（`describe/run` 实测正常）。README `:26-27` "换 harness 不用改插件" 在 import 层面**成立**。

**不成立/未文档化的部分**：新 harness 必须自行发现并复刻以下 6 条**契约没写的隐式约定**，否则插件跑不起来或行为不一致：

| 编号 | 隐式约定 | 实现位置 | 契约是否写了 |
|---|---|---|---|
| H-1 | manifest 读取必须容错（utf-8-sig、坏目录用 `"!dir"` 键、name 与目录可不一致） | `registry.py:22-24,87-131` | ❌（§1 只说"目录必须含 manifest.json"） |
| H-2 | 调用命令固定 `python -m plugins.<dir_name>.cli run --stdin`，params 走 stdin 一行 JSON | `dispatch.py:237-238,258` | 部分（§5 有 `--stdin`，未说"harness 必须用它"） |
| H-3 | stdout 允许插件额外打日志（从后往前找第一个含 `ok` 的 JSON 行） | `dispatch.py:78-91` | ❌（§5 要求"stdout 只一行"） |
| H-4 | 分发层会用 `INTERNAL/TIMEOUT/BUSY` 合成信封，且 `meta.version="?"` | `dispatch.py:69-75,166-172,196-203,286-293` | ❌（错误码总表无 `BUSY`；合成信封未定义） |
| H-5 | inproc 模式必须构造 ctx（含契约外 `deadline`），子进程模式 ctx 为空 | `dispatch.py:121-223` vs `:225-326` | ❌（§3 只说 ctx 有什么，没说哪条路径才给） |
| H-6 | 超时/并发/降级语义：`INPROC_MAX=8` 信号量、`BUSY` 快速失败、`ORCH_*` 环境变量 | `dispatch.py:37-45,166-172`、`agent_loop.py:51-72`、`llm.py:48-51` | ❌（§8 只写耗时预算） |

**结论**：换 harness 的真实成本 = "按 `registry.py + dispatch.py` 复刻 326 行行为"，契约只覆盖了其中约 1/3；这不是契约问题而是**契约缺章**（P0-4）。

### 4.4 与 README / docs 宣称的"零改动"逐条对账

| 宣称（位置） | 原文 | 审查结论 | 证据 |
|---|---|---|---|
| `README.md:26-27` | "能力层（插件）只依赖 manifest.json + 信封协议，不依赖 orchestrator。换 harness 不用改插件。" | **半成立**：插件不依赖 orchestrator ✅；但依赖 `pluginlib` 具体模块（K-09）、依赖 `excel2mysql` 核心（K-08）、依赖 `.env`（K-10）→ "只依赖 manifest + 信封"不准确 | grep 结果 + `_paths.py`/`compat.py` |
| `README.md:330` | 插件契约/e2s/nl2s/guard/dml 机制"不用动" | **仅对新增业务库成立**；新增插件/替换插件需改 ≥5/≥8 文件（4.1/4.2） | 4.1、4.2 表 |
| `README.md:342`、`docs/接入新库.md:87,101` | 售后工单演练"代码改动 0 行"、"平台会自动发现新库，不需要改代码" | **对"新增库语义配置"成立**（`data/semantics/*.json` 自动扫描 `metrics.list_dbs:59-70`）；但与本报告的"新增插件"不是同一命题，README 把两者混在一起表述 | `plugins/nl2s/metrics.py:59-70`、`data/semantics/` 存在 |
| `orchestrator/README.md:128`、`orchestrator/__init__.py:5` | "orchestrator 内不含任何表名、字段名、业务规则" | **不成立**：`route.py:47-92` 业务实体词/状态枚举/会员等级映射、`:219-256` dml 模板名与参数键；`main.py:6,126,149` 出现 `excel_import`/nl2s | 第 3.1 节 K-04 |
| `contract/plugin_protocol.md:4` | "主 LLM 只读 manifest.json，永远不读插件源码" | **不成立**：`main.py:149`；平台 `server.py:194,355,381,586,927` | K-01/K-15 |
| `contract/plugin_protocol.md:3,8-16,114,126-138` | 唯一标准只覆盖 e2s/nl2s 两插件 | **不成立**：4 插件；dml/kb 的接口约定无契约来源 | 第 1.3/1.5 节 |
| `orchestrator/README.md:38`、`contract:169-173` | "LLM 跳数恒为 1 或 2"、"只允许两跳" | **默认关闭时成立**；开 `ORCH_AGENT_LOOP` 后最多 4 次（`agent_loop.py:18,148,219`） | C-08 |

---

## 5. 严重度排序（证据 → 影响 → 可执行修复）

### P0（必须先修，否则契约/验收失效）

| # | 问题 | 证据（file:line + 实测） | 影响 | 修复建议（可执行） |
|---|---|---|---|---|
| **P0-1** | **tools token 预算硬违约，且无降级档可退** | `router.py:28`（300）、`router.py:55-63`（TIERS 末档 `name_only`）；实测 `--check`：4 插件 `est_tokens=331, within_budget=false`；2/3/4 插件分别为 158/243/331；当前 4 个 tool 的 `description` 全为 `''`；`main.py:222-227` 只记录不处置 | 契约 §8 `manifest 注入 < 300 token` 现场违约；模型只能按名字选插件（描述全空），错选率上升；第 5 个插件必然继续恶化 | ①`TOOL_TOKEN_BUDGET` 提到 ≥450 并在 `build_tools` 超预算时 `raise`/返回 `problems`，由 `main.handle` 明确报错而非静默继续；②新增第 6 档 `bare`（只有 name）；③加离线断言：`est_tokens<=budget` 作为一个 test（当前无此测试）；④若坚持 300，则强制瘦身 manifest（见 P1-3），kb/e2s 各减 60+ 字 |
| **P0-2** | **调度层直接 import 插件源码（分层倒置）** | `main.py:149`；实测 `main.known_dbs()` 后 `plugins.nl2s.metrics in sys.modules == True`；违反 `contract:4`、`orchestrator/__init__.py:5`；`try/except pass`（`:148-152`）把失败静默吞掉 | 删/换/改 nl2s 会让 orchestrator 决策前的 known_dbs 行为静默退化；契约"只读 manifest"失效；新增 harness 无法复用 | ①`known_dbs()` 改为**纯文件**：扫 `data/semantics/*.json` 文件名 + `data/catalog/*/` 子目录（不需要 import nl2s）；②把该函数移到 `pluginlib` 或 platform；③加回归测试：在 `plugins/nl2s` 不可 import 的环境下 `known_dbs()` 仍返回非空 |
| **P0-3** | **CLI 契约违约：3/4 插件在参数形式错误时 traceback + exit 1 + 无信封** | `pluginlib/cli.py:29`（IndexError）、`:31`（open 未捕获）、`:48`（ctx 丢失）；实测 kb/dml/nl2s `run --params`（缺值）/`--params-file 缺失` → `IndexError`/`FileNotFoundError`、`exit=1`、stdout 无 JSON；对照 e2s `exit=2`+信封（`e2s/cli.py:61-121`） | 契约 §5 被违反；任何按契约直调 CLI 的脚本/网关/新 harness 拿到 Python 栈而不是 `BAD_PARAMS`；kb 的 cli.py 注释已记录"没有 cli.py 时子进程链路全挂"，说明 CLI 是真实入口 | ①`pluginlib/cli.py:28-37` 全部包 try/except，缺值/读文件失败 → 输出 `BAD_PARAMS` 信封 + `return 2`；②`:42-45` 的 meta 补齐 `elapsed_ms/plugin/version`；③删除 e2s 自写外壳，统一到 pluginlib（R-01）；④`test_cli_contract.py`：对 4 插件跑 6 种错误调用，断言 exit∈{2,3} 且 stdout 恰一行 JSON |
| **P0-4** | **契约文档 v1 落后于实现（只定义 2/4 插件、缺 6 条隐式约定）** | `contract:3,8-16,114,126-138`（2 插件）；`dml/manifest.json:9-11`（`object` 参数）、`:14-21`（`options`）；错误码 `KB_UNAVAILABLE/LLM_UNAVAILABLE`（`kb/plugin.py:205`、`nl2s/plugin.py:270`）；`dispatch.py` 的 H-1~H-6 约定均无契约来源 | 新插件作者无依据（只能抄现有插件）；验收方无标准（本报告 1.3/1.4 的"违背"本质是文档缺失）；换 harness 要逆向读 326 行 `dispatch.py` | ①发 contract v2：补 dml/kb 与 §6 职责表、`params.type` 支持 `object`（含 `properties` 子校验）、manifest 扩展字段（`options`/`enum`/`returns`）、ctx 提供时机（inproc only / 子进程为空）与 `deadline` 取舍、分发层合成错误码（`BUSY/TIMEOUT/INTERNAL/PLUGIN_UNAVAILABLE/UNKNOWN_TOOL`）、stdout 容错规则（H-3）；②`contract/` 加 `CHANGELOG` 与"契约→测试"映射表，保证每条硬约束都有用例 |

### P1（应尽快修，影响扩展与一致性）

| # | 问题 | 证据（file:line + 实测） | 影响 | 修复建议（可执行） |
|---|---|---|---|---|
| **P1-1** | **ctx 契约只在 inproc 成立；子进程模式 timeout_s/dry_run/catalog_dir/trace 全失效，另有死字段 `deadline`** | `dispatch.py:237-238`（cmd 只传 params）、`pluginlib/cli.py:48`（`run_func(params)`）、`pluginlib/validate.py:76-77`（ctx=`{}`）；`dispatch.py:174-178`（inproc ctx 含契约外 `deadline`）；实测 `grep deadline` → 无插件消费；`CATALOG_DIR` 实测 inproc 覆盖 env（C-12） | 同一插件"测的路径"和"跑的路径"不同；`--timeout 30` 对插件内部无效；降级/超时行为不可复现 | ①CLI 增加 `--ctx-file`（或 `--ctx '{"timeout_s":30,"dry_run":false}'`），`dispatch` 子进程把除 `trace` 外的 ctx 一并传（trace 用 `--trace` 开关→stderr）；②删除 `deadline` 或写入契约并让 nl2s/e2s 在长循环里真正检查；③`paths.CATALOG_DIR` 改成读 `CATALOG_DIR` env 并作为唯一来源 |
| **P1-2** | **参数校验双实现且口径不同** | `pluginlib/validate.py:22-71` vs `router.py:362-401`；实测 `db=123`：pluginlib→`BAD_PARAMS`，router→`{'db':'123'}`；未知参数：pluginlib 静默丢、router 记 problem；router 不校验 `min/max`（`validate.py:61-65` 有） | CLI 与 orchestrator 同一模型输出结果不同；`min/max` 在 orchestrator 全链路失效（dml 靠 executor 二次兜） | ①`validate_params(manifest, params, coerce=True)` 增加"模型友好"模式（string 强转、未知参数记 problem 而非丢弃），router 直接调用它；②删除 `router._coerce_params` 的类型分支，只保留"未知参数报告"；③测试：同一组脏参数分别过 CLI/`coerce` 断言最终 params 一致 |
| **P1-3** | **契约 §2 硬上限被违反（3 处）且只 warning** | `e2s/manifest.json:6`=94 字、`kb/manifest.json:5`=107、`:6`=49；`registry.py:19`（LIMITS）+`:80-83`（warnings）；实测 WARN 3 条 | 直接挤爆 P0-1 的 tools 预算；"硬约束"名存实亡；新插件作者有样学样 | ①registry 把超限从 warning 升级为 `error`（该插件不进入 tools，但保留在 problems）；②瘦身：e2s 的 when_not_to_use 拆出 kb 说明（跨插件内容移出 manifest，见 K-18）；kb when_to_use 只留"问制度/流程文档用这个" |
| **P1-4** | **第 4 个插件 kb 在调度层有功能洞（循环看不到内容、summary 不裁剪）** | `agent_loop.py:91-102` 实测 kb 信封→`{'ok':True,'columns':[],'row_count':0,'rows':[],'truncated':False,'sql':'','path':'kb'}`；`router.py:262-297` 实测 40 条 `hits` 保留 40；`main.py:389`/`render.py:76` 只对 nl2s | 循环模式下 kb 等于"返回空结果"，模型无法基于检索内容作答；`top_k` 可被模型传大（`kb/plugin.py:237` 无上限）→ 大 `hits` 原样进总结 prompt（token/PII） | ①`route` 之外的通用化：manifest 声明 `returns.fields`/`data_view`（如 kb 声明 `{"items":"hits","item_title":"ref"}`），`observation/_shrink` 按声明投影；未声明时按"非 rows 的 list 字段取前 N 条"兜底；②`top_k` 在 pluginlib 加 `max`（如 20）或在 kb 内 clamp；③补充 kb 的循环/总结回归用例（当前 `test_agent_loop` 只覆盖 fakesql） |
| **P1-5** | **错误码治理失效：6 码未登记、5 码未入契约表、2 插件静默改写 INTERNAL** | 实测枚举：发出 16 码，其中 `KB_UNAVAILABLE`/`LLM_UNAVAILABLE` 两处皆无；`PATH_NOT_ALLOWED/BUSY/TEMPLATE_UNSAFE/AFFECTED_MISMATCH` 契约表无；`PLUGIN_UNAVAILABLE`(main.py:280)/`UNKNOWN_TOOL`(agent_loop.py:179)/`PREVIEW_FAILED`(server.py:132) 契约外；改写点：`e2s/plugin.py:98-101`、`nl2s/plugin.py:460`（对比 `pluginlib/envelope.py:36-39` 注释） | 失败处置（`router.handle_failure`）拿到 INTERNAL 而非 `LLM_UNAVAILABLE` → 模型无法据此判断"改参重试 vs 告知用户"；前端/审计失真 | ①错误码单一注册表下沉到 `pluginlib/envelope.py` 并同步 `contract` §4 表；②删除插件内 `_fail` 的 INTERNAL 改写（未登记码保留原值 + hint="未登记错误码"）；③加离线测试：扫描源码中出现的 `fail("CODE")` 字面量，断言全部在 `ERRORS`；④`pluginlib.ERRORS` 里未使用的 `CONFIRM_REQUIRED` 要么接入 gate，要么删 |
| **P1-6** | **同一 manifest 在 3 条投影/2 条决策路径上内容不一致；`options`/`examples` 契约外** | `router.py:83-104`（tools 无 examples、无 options）、`:186-188`（options 只进文本）、`:458-473`（`_json_fallback` 无 options）；实测 `order_ship` 在决策文本有、降级 prompt 无；`build_tools` 不同档 dml `params` 类型 string/object 不一致（C-15） | 原生 function calling 与降级模式看到的插件信息不同；降级模式下 dml 模板名只能靠猜（README `:102-109` 就记录过"模型把 mode 填成 read_only"的同类问题）；dml 的 `params` 对象在 full 档被声明为 string，模型会传 JSON 字符串导致二次校验失败 | ①单一 `manifest_view(manifest, level)` 函数产 tools/文本/降级三份视图，加测试断言三者字段集一致；②`options` 变为契约字段，并把 dml 的 task 转成 tool `parameters.properties.task.enum`；③`params` 支持 `object`（含 `properties`），`_param_schema` 递归透传 |

### P2（治理/整洁，排期修）

| # | 问题 | 证据 | 影响 | 修复建议 |
|---|---|---|---|---|
| **P2-1** | 路径推导重复 31 文件；`paths.py` 宣称"集中"却未被遵守；`RUNS_DIR`/`ensure_import_path` 死代码 | 附录 A.6 清单；`paths.py:2,12,18`（无引用）；`dispatch.py:99-118` 又手推 package_root | 换机器/换目录时漏改一处就出现"插件找不到 catalog"类问题 | 下沉 `pluginlib/paths.py`（AGENT_ROOT/DATA/CATALOG/PLUGINS_ROOT + `read_env_value` + `fix_stdio`），插件与 harness 共用；删除死代码 |
| **P2-2** | `registry` API 冗余 + 重复扫描 | `registry.py:134-157`（manifests/get）；仅 tests 使用：`test_router.py:15`、`test_agent_loop.py:27`、`test_registry.py:26,54`；`main.py:93-98` `_find_record` 每次重扫（一次 handle 2~3 次） | 无功能影响，目录大时多几 ms；`_find_record` 与 `load` 结果可能不一致（两次扫描间插件被写） | `load()` 返回 records 映射供 `_find_record` 查；`manifests/get` 标注测试专用 |
| **P2-3** | `dispatch.describe` 生产未使用；契约 §5 `describe` 无交叉校验价值 | `dispatch.py:305-326` 仅 `test_dispatch.py:115` 调用；4 插件 `describe` 都打印同一份 `manifest.json`（plugin.py 的 MANIFEST 就是从该文件 load） | 少了一个能发现"manifest 与插件实现不一致"的校验机会 | 要么删 `describe`，要么让 manifest 增加 `impl_version`/`capabilities` 由插件运行时上报并做一致性校验 |
| **P2-4** | `dry_run` 语义双重 | `dispatch.py:142-145,246-249`（分发层短路，不调插件）；`ctx.dry_run` 又被传给插件（`nl2s/plugin.py:146`、`e2s/plugin.py:328`）但永远收不到 True | `--dry-run` 只验证"能分发"，不验证参数；维护者容易误以为 dry_run 生效 | 二选一：分发层短路 OR 传 ctx 给插件；建议保留短路但把 `ctx.dry_run` 从契约删除，另加 `--validate-only` 走真插件（`guarded` 会校验参数） |
| **P2-5** | 文档陈旧/数字过期 | `README.md:1`（三个插件）、`README.md:101-105`（2 插件 158 token）、`orchestrator/README.md:76`（2 插件）、`README.md:356-364`（"7 个套件"，实为 `run_all_tests.py:38-79` 共 38 套件）；`contract` §1 目录树无 dml/kb | 新人/验收方按文档核对会得出错误基线 | 每份文档标注"生成日期 + 对应 commit"；把 `--check` 输出作为 README 数字的唯一来源（CI 对比） |
| **P2-6** | 插件文档互相点名 + 契约示例与实现不符 | `e2s/manifest.json:6` 提 kb；`kb/manifest.json:6` 提 nl2s/dml/e2s；`dml/manifest.json:6` 提 nl2s/e2s；`contract:118` 示例 `--params '{"path":"x.xlsx"...}'` 而 e2s 实际只允许 `data/uploads`（`e2s/plugin.py:37-61`） | 替换/改名插件要同步改别人的 manifest；契约示例照抄会 `PATH_NOT_ALLOWED` | 跨插件说明移到 README/平台；契约示例改成 `data/uploads/orders.xlsx` 并注明 `ALLOWED_ROOTS` |

---

## 6. 只读审查声明

**本次审查全程只读：未修改、未删除、未移动任何源码、配置或数据文件；未新增任何插件/manifest/env；未启动平台服务；未调用任何 LLM。**

- 唯一写入：本报告 `results/audit/20261121/01-contract-orchestrator.md`。
- `git status --porcelain`（审查结束）仅显示 `?? results/audit/`（审计报告目录，属预期产物）；`plugins/`、`orchestrator/`、`contract/`、`pluginlib/`、`platform_app/`、`data/` 全部无变更。
- 所有实测命令均为读/执行类：`orchestrator/main.py --check`、`run_all_tests.py --only orchestrator.tests`、各插件 `cli describe / run`（参数错误路径与 `FILE_NOT_FOUND` 只读路径，未触达建表/写库）、`orchestrator`/`pluginlib` 的纯函数调用。数据库只读了 catalog 目录清单与既有库名，未写入。

---

## 附录 A：实测命令与原始输出（节选）

> 统一 `$PY = E:\dify实战\excel2mysql\.venv\Scripts\python.exe`，`$env:PYTHONIOENCODING="utf-8"`，cwd = `E:\dify实战\agent-plugins`。

### A.1 工具预算（P0-1 证据）

```powershell
& $PY -m orchestrator.main --check
```

```json
"tools_info": {"tier": "name_only", "est_tokens": 331, "budget": 300,
               "within_budget": false, "plugins": ["dml","e2s","kb","nl2s"]}
"decision_prompt_est_tokens": 750
```

按插件数递推（同一脚本，只换 manifests 子集）：

```
e2s+nl2s               tier=name_only  tools_est= 158 within=True  decision_prompt_est= 468
e2s+nl2s+dml           tier=name_only  tools_est= 243 within=True  decision_prompt_est= 625
e2s+nl2s+dml+kb        tier=name_only  tools_est= 331 within=False decision_prompt_est= 750
```

当前 tools 质量（description 全空）：

```
tier: name_only est: 331 within_budget: False
dml   description='' params={"db":{"type":"string"},"task":{"type":"string"},"params":{"type":"object"},"dry_run":{"type":"boolean"}}
e2s   description='' params={"path":…,"db":…,"table":…,"mode":…}
kb    description='' params={"mode":…,"question":…,"path":…,"title":…,"top_k":…}
nl2s  description='' params={"db":…,"question":…,"max_rows":…}
```

### A.2 CLI 契约（P0-3 证据）

```powershell
& $PY -m plugins.kb.cli run --params            # 缺值
```

```
File "…\pluginlib\cli.py", line 29, in make_cli
    raw = argv[argv.index("--params") + 1]
IndexError: list index out of range
exit=1
```

```powershell
& $PY -m plugins.kb.cli run --params-file Z:\no_such_file.json
```

```
File "…\pluginlib\cli.py", line 31, in make_cli
    with open(argv[argv.index("--params-file") + 1], encoding="utf-8") as f:
FileNotFoundError: [Errno 2] No such file or directory: 'Z:\\no_such_file.json'
exit=1
```

nl2s 走同一 `make_cli` 路径（`nl2s/cli.py:20-25` → `compat.py:16-17`），同样违约：

```powershell
& $PY -m plugins.nl2s.cli run --params
```

```
    raw = argv[argv.index("--params") + 1]
IndexError: list index out of range
exit=1
```

对照组（e2s 自写外壳）：

```powershell
& $PY -m plugins.e2s.cli run --params
```

```
{"ok": false, "error": {"code": "BAD_PARAMS", "message": "--params 后面要跟一个 JSON 字符串", "hint": "检查参数名和 JSON 格式"}, "meta": {"elapsed_ms": 0, "plugin": "e2s", "version": "1.0.0"}}
exit=2
```

`BAD_PARAMS` 经 `pluginlib.make_cli` 的退出码（证明 e2s 注释 `e2s/cli.py:14-18` 已过期）：

```
kb : {"ok": false, "error": {"code": "BAD_PARAMS", …}} exit=2
dml: {"ok": false, "error": {"code": "BAD_PARAMS", "message": "未知模板: bogus", …}} exit=2
e2s: {"ok": false, "error": {"code": "BAD_PARAMS", "message": "path 不能为空", …}} exit=2
```

JSON 解析失败信封缺 meta 字段（C-04）：

```powershell
& $PY -m plugins.kb.cli run --params '{bad json'
```

```
{"ok": false, "error": {"code": "BAD_PARAMS", "message": "JSON 解析失败: …", "hint": "检查引号转义"}, "meta": {"plugin": "kb"}}
exit=2
```

`describe` 四插件均为 1 行 JSON / exit 0（契约 §5 这部分符合）：

```
e2s : lines=1 exit=0
nl2s: lines=1 exit=0
dml : lines=1 exit=0
kb  : lines=1 exit=0
```

### A.3 调度层 import 插件源码（P0-2 证据）

```powershell
& $PY -c "…from orchestrator import main; main.known_dbs(); print('plugins.nl2s.metrics' in sys.modules)…"
```

```
plugins.nl2s.metrics imported by orchestrator.main.known_dbs: True
plugins.nl2s imported modules: ['plugins.nl2s', 'plugins.nl2s.metrics']
```

### A.4 manifest 长度（P1-3 证据）

```powershell
& $PY -c "…for n,r in registry.discover(): print(字段长度)…"
```

```
plugins: ['dml', 'e2s', 'kb', 'nl2s']
bad: []
WARN e2s | when_not_to_use 长度 94 超契约上限 40 字
WARN kb | when_to_use 长度 107 超契约上限 40 字
WARN kb | when_not_to_use 长度 49 超契约上限 40 字
```

```
dml   summary=21 when_to_use=30 when_not_to_use=23 params=4 options=True
e2s   summary=47 when_to_use=26 when_not_to_use=94 params=4 options=False
kb    summary=54 when_to_use=107 when_not_to_use=49 params=5 options=False
nl2s  summary=25 when_to_use=22 when_not_to_use=31 params=3 options=False
```

### A.5 错误码枚举（P1-5 证据）

```powershell
# 扫描 plugins/orchestrator/platform_app 中 fail("CODE")/_fail("CODE")/E2SError/DmlError/_synthetic
```

```
AFFECTED_MISMATCH     未在契约错误码表
BAD_PARAMS
BUSY                  未在契约错误码表
DB_UNAVAILABLE
FILE_NOT_FOUND
INTERNAL
KB_UNAVAILABLE        未登记 pluginlib.ERRORS; 未在契约错误码表
LLM_UNAVAILABLE       未登记 pluginlib.ERRORS; 未在契约错误码表
NO_SCHEMA_FOUND
PARSE_FAILED
PATH_NOT_ALLOWED      未在契约错误码表
SQL_FAILED
SQL_UNSAFE
TEMPLATE_UNSAFE       未在契约错误码表
TIMEOUT
UNSUPPORTED_FORMAT
```

另有 dict 形式合成码：`PLUGIN_UNAVAILABLE`（`main.py:280`）、`UNKNOWN_TOOL`（`agent_loop.py:179`）、`PREVIEW_FAILED`（`platform_app/server.py:132`）——均不在契约表。

### A.6 路径推导重复计数（P2-1 证据）

```
# grep 'dirname(os.path.dirname(...))' 于非测试/非临时目录
files with path bootstrap duplication: 31
（插件侧：e2s/_paths.py、kb/_paths.py、nl2s 8 处、dml 3 处；
  平台侧：auth.py:38、server.py:28、transcript.py:24、stats_report.py:29/34；
  其他：api-gateway/gateway.py:41、stock-flow/src/db.py:7；tests 若干）
```

### A.7 第 4 插件在循环/总结中的洞（P1-4 证据）

```python
observation({'ok': True, 'data': {'path':'kb','hits':[{...}],'refs':[...],'top_k':2}})
# → {'ok': True, 'columns': [], 'row_count': 0, 'rows': [], 'truncated': False, 'sql': '', 'path': 'kb'}
_shrink({'path':'kb','hits':[40 条]})
# → hits len after _shrink: 40
```

### A.8 参数校验双口径（P1-2 证据）

```
pluginlib.validate_params(db=123): ({}, '参数 db 应为字符串')
router._coerce_params(db=123)   : ({'db': '123', 'question': 'q'}, [])
pluginlib.validate_params(extra): ({'db': 'd', 'question': 'q', 'max_rows': 100}, None)
router._coerce_params(extra)    : ({'db': 'd', 'question': 'q'}, ['忽略未知参数 x'])
```

### A.9 契约/工具 schema 类型不一致（P1-6 证据）

```
--- budget 100000 tier full
   dml params.params -> {"type": "string", "description": "模板参数：定位键+目标值+预期当前值"}
--- budget 300 tier name_only
   dml params.params -> {"type": "object"}
```

```
options 出现在降级 prompt 里: False
order_ship 出现在决策文本 prompt 里: True
```

### A.10 `CATALOG_DIR` 配置口径（C-12 证据）

```powershell
$env:CATALOG_DIR="C:\tmp\custom_catalog_probe"
& $PY -c "from orchestrator import paths; print(paths.CATALOG_DIR); from plugins.nl2s import plugin as nlp; print(nlp.DEFAULT_CATALOG_DIR)"
```

```
orchestrator.paths.CATALOG_DIR = E:\dify实战\agent-plugins\data\catalog
nl2s.DEFAULT_CATALOG_DIR      = C:\tmp\custom_catalog_probe
env CATALOG_DIR               = C:\tmp\custom_catalog_probe
```

### A.11 基线复核（未违反纪律）

```powershell
& $PY run_all_tests.py --only orchestrator.tests
```

```
套件 6  通过 6  失败 0
（插件注册表 5 用例 / 意图路由 26 / 进程内分发 10 / LLM 熔断与降级 14 / 降级模式 5 / 工具循环 13）
```

说明：本报告结论**不依赖**这些套件——它们全部通过恰恰说明 P0/P1 问题**当前没有用例覆盖**（例如无 tools 预算断言、无 CLI 异常路径用例、无 kb 循环用例）。

---

## 附录 B：本次未覆盖 / 无法验证的项（如实声明）

| 项 | 原因 |
|---|---|
| 真实 LLM 决策质量（工具描述为空导致错选率） | 纪律禁止调用 LLM；只能从 schema 侧证明描述为空 |
| 平台端 HTTP 全链路（8800 未启动） | 纪律要求不启动平台服务（QA 占用）；平台耦合结论为静态代码 + grep 证据 |
| 真实 MySQL 语义/口径正确性 | 属 DB 套件范围（基线 35/35 已由 root 跑过），非本任务；本次未连库执行 SQL |
| 并发下 inproc 信号量 BoundedSemaphore 释放语义 | 需压测，本任务不涉及；`dispatch.py:184-189` 的 `finally` 释放路径在超时后由失控线程持锁，属已知设计（文档已声明"跑飞线程不释放配额"） |
| `subprocess` 模式下插件 stdout 混入日志的所有形态 | 已由 `test_dispatch.test_loggy_stdout_still_parsed` 覆盖单种；极端形态（日志含 `{...ok...}` 伪 JSON）未构造 |
