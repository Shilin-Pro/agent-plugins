# 10 · 对《高阶 Agent 框架技术栈与落地路线》的审计与评价

> 审计对象：`docs/高阶Agent框架技术栈与落地路线.md`（233 行，2026-11-22 整理）
> 审计方式：逐条把文档的论断/数字/行号拿到代码与运行环境里核对；能跑的就跑，
> 能查库的就查库。**只认实测，不认文档自述。**
> 审计时间：2026-11-22
> 结论摘要：文档的**方法论判断基本正确且有价值**；但**约 1/3 的量化数字已过期**，
> 且漏掉了一个比它自己列出的 R1 更严重的隐患（生成物 catalog 已与真实库不一致）。

---

## 一、总体评价

| 维度 | 评分 | 说明 |
|---|---|---|
| 问题意识 | **A** | 准确指出"缺的不是框架，是 R1/R2/R3 + 评测口径"，这是对的 |
| 分层框架（Runtime/Framework/Harness） | **A-** | 三层划分有解释力，且正确指出 `orchestrator` 是 harness+framework 混合体 |
| 选型结论（不上多智能体/不上 LangGraph） | **A** | 用"协调税 + 工具数 < 10 + 紧耦合"论证，标准可操作，不是拍脑袋 |
| 与代码的一致性 | **C+** | 结构性论断基本对；数字和行号有 6 处已漂移 |
| 遗漏项 | **C** | 漏了 catalog 生成物过期（比 R1 更危险）、status_groups 跨表静默错配 |

一句话：**这是一份"方向正确、数字需要重跑"的落地文档**。按它的 P0/P1 去做是对的，
但不能直接引用其中的数字对外或写进验收基线。

---

## 二、逐条核对结果

### 2.1 文档说对的（已验证）

| 文档论断 | 核对结果 | 证据 |
|---|---|---|
| `agent_loop.py:51-55` 预算常量 | ✅ 完全一致 | `MAX_STEPS=3` / `HARD_MAX_STEPS=5` / `PER_CALL_TIMEOUT_S=45` / `OBS_MAX_ROWS=20` / `OBS_MAX_CHARS=4000` |
| tools token 313 / 预算 360 | ✅ 一致且 `within_budget=true` | `python -m orchestrator.main --check` |
| gate 状态机 + TTL 600 + 原子抢占 | ✅ 一致 | `gate.py:53 PENDING_TTL=600`；`claim()` 用 `UPDATE ... WHERE status='PENDING' AND expires_at>?` |
| 写插件集合与免确认白名单 | ✅ 一致 | `WRITE_PLUGINS={"dml","e2s","kb"}`；`CONFIRM_EXEMPT_MODES={"e2s":("inspect",),"kb":("search","status")}` |
| 语义层 8 指标 / 8 维度 | ✅ 一致 | `data/semantics/excel_import.json`：metrics=8，dimensions=8，status_groups=5 |
| 指标路径 0 次 LLM | ✅ 一致 | 实测「本月销售额」`prompt_chars=0, gen_ms=0, path=metric` |
| 200 题评测结构与三率 | ✅ 一致 | 20 场景×5 + 20 反例×5 = 200；实测 覆盖率/准确率/拒绝率 100/100/100 |
| 200 题不能对外承诺准确率 | ✅ README 自己也这么写 | `README.md:317-319` 明确声明是回归集 |
| 不用 LangGraph / 不做多智能体 | ✅ 判断合理 | 4 插件、29k 行、单 orchestrator，确实没到拆分阈值 |
| R2：observation 看不见 kb 的 hits | ✅ **实测确认** | 喂 kb 信封 `{hits:[40条]}` → `observation()` 返回 `rows:[]`，`hits` 被丢弃 |

R2 的实测输出（这条文档说得完全对，而且影响比它描述的更大）：

```python
observation({'ok':True,'data':{'hits':[40 条制度],'total':40}})
# → {'ok':True,'columns':[],'row_count':0,'rows':[],'truncated':False,'sql':''}
# hits 完全消失，模型在工具循环第 2 步看到的是"查到了 0 行"
```

### 2.2 文档说错 / 数字已漂移的（6 处）

| # | 文档原文 | 实测 | 影响 |
|---|---|---|---|
| 1 | §1.2「`audit` 表 **14 处**调用点」 | **32 处** `STORE.add_audit(` | 低估覆盖度，会让读者以为审计还不全 |
| 2 | §1.2「200 题评测 + **46 套件**回归」 | **50 套件**（全绿） | 数字过期 |
| 3 | §2.3「8843 → 6538 → **1753 字符**（原始 schema 的 20%）」 | 真实非指标题 `prompt_chars` **恒为 2000**（顶到 `MAX_PROMPT_CHARS=2000` 硬上限） | **这条最需要注意**：不是"切到 1753 还有余量"，而是"常态满载、余量为 0" |
| 4 | §2.6「三层：归一化 → 精确 → **模糊（长度差≤4 且相似度≥0.82）**」 | **模糊匹配已被删除**。`qcache.py:17` 明确写「为什么删掉了模糊匹配…正确率仅 10%，5 题误命中」；现在只有 `sqlfp / exact / syn` 三层，**零模糊** | 文档把已废弃的危险设计写成了现状，会误导后续维护者加回来 |
| 5 | §2.6「完整链路 10~12s，命中 0.14~0.45s，**约 27 倍**」 | 数字本身合理（实测命中 4~7ms、未命中 1.3~5.2s），但"10~12s"是旧模型/旧链路的量级；当前 2 跳实测 1.3~5.2s | 倍数关系变了，不宜再引用 27 倍 |
| 6 | §2.3「本地 qwen3.5:4b 截断 65%」 | 历史实验，当前配置是 DeepSeek 官方（`num_ctx` 问题不存在） | 属于"历史教训"，但没标注时态，容易被当成现状 |

### 2.3 文档列了但**确实没做**的（P0/P1 状态核对）

| 文档条目 | 实际状态 | 证据 |
|---|---|---|
| **P0-1** `E2S_PROTECTED_TABLES` 保护 stock-flow 表 | ❌ **完全没做** | 全仓库搜不到该变量；`plugins/e2s/plugin.py:462` 直接调 `core.drop_and_create(...)`，而 core 里是 `DROP TABLE IF EXISTS`。平台层只有 `ack_overwrite`（`server.py:1726`），**只在网页导入路径生效，插件直连/CLI 路径无保护** |
| **P0-2** `data/eval/<db>/golden_cases.jsonl` + pass^k | ❌ **完全没做** | `data/eval` 不存在；全仓库无 `pass^k` / `golden_cases` |
| **P1-1** observation 按 `returns.fields` 投影 | ❌ 没做（见上表 R2 实测） | `agent_loop.py:89-126` 只认 `rows` |
| **P1-2** validate 递归 object + 删 router 类型分支 | ❌ 没做 | `pluginlib/validate.py` 的 `TYPES` 只有 string/integer/number/boolean，**没有 object 递归**；`router.py:426 _coerce_params` 仍是独立第二套实现 |
| **P1-3** 业务词拆到 `data/business/<db>.json` | ❌ 没做 | `orchestrator/route.py` 仍有 **39 行**业务词（订单/退款/发货/会员/`order_ship`/`refund_finish` 正则与枚举） |
| **P2-1** MCP Server 化 | ❌ 没做 | 全仓库无 MCP 相关代码 |
| **P2-2** 可观测四件套 | ⚠️ 部分 | `stopped_by="budget"` 有埋点（`agent_loop.py:151,168,181,189`），但**没有聚合统计与告警**；`turn_trace`/`audit` 有，缺统一 span id |
| **P3** 灰度与回滚 | ❌ 没做 | 无 shadow/canary、无 prompt/工具版本化回滚 |

**结论：文档的 §4 落地路线，8 条里 6 条未开工。** 文档写得很清楚，但它是"计划"不是"现状"——
这点文档自己在 §0 有声明，但 §2 又把已完成和未完成混在同一节的语气里（"六个已经落地的高阶设计"），
读起来容易误判。

---

## 三、文档**漏掉**的两个更严重问题

这两条是我在核对时发现的，文档完全没提，但危险程度高于它列出的 R1/R2。

### 3.1 【比 R1 更严重】catalog 是生成物，但已被手工/外部改库改过期

文档 §1.2 把 `data/catalog/<db>` 当作事实源，`nl2s` 也确实拿它当选表与字段白名单。
但 catalog 是 **e2s 导入时生成的一次性产物**，而 `stock-flow` 会在导入**之后**用
`ALTER TABLE` 改真实表——catalog 不会自动重建。

实测两处硬冲突：

| catalog 里写的 | 真实库/实际 schema | 后果 |
|---|---|---|
| `03_dim_product.md`：`status` 取值 `on_sale / off_shelf`（两态） | `stock-flow/sql/01_schema.sql:56` 改成 `producing/on_sale/sold`（三态） | 模型按 catalog 只会枚举两态，问"在产的商品有多少"会被判成"枚举里没有"→ 拒绝或猜 |
| `04_fact_order.md`：`order_status` 取值 `completed / cancelled` | 实测真实库 7 个值：`completed, cancelled, shipped, paid, refunded, pending_payment, closed` | 同上；且语义层 `status_groups` 用了 6 个状态，与 catalog 的 2 个直接矛盾 |

这不是"双源"（两个源都写对但重复），而是**一个源已经错了**。文档的 R1 建议
（"口径唯一源 = data/semantics"）解决不了它——因为选表/校验走的是 catalog，
而 catalog 是过期生成物。

**建议**：在 `run_all_tests.py` 加一条 `catalog_freshness` 校验（比对 catalog 的
列/枚举与 `information_schema`），或让 `nl2s` 在 `check_tables/check_columns` 失败时
触发一次 catalog 重建。这条应升为 **P0**。

### 3.2 `status_groups` 是全局命名空间，跨列复用会静默出错

`data/semantics/excel_import.json`：

```json
"status_groups": {
  "paid":         ["completed","paid","refunded","shipped"],   // 用于 order_status
  "refund_done":  ["completed"]                                  // 用于 refund_status
}
```

问题：组名不带列绑定，`{status:refund_done}` 写进 `order_status` 过滤也**语法合法、
能跑、不报错**，结果是"已完成订单 12 行"被当成"退款完成的单"。`semantics_lint`
的 `_check_placeholders()` 只校验"组名存在"，**不校验组名与列的绑定关系**。

当前 3 个指标恰好都用对了（`refund_amount` 用 `r.refund_status IN {status:refund_done}`），
所以是**潜在风险**不是线上 bug。但只要有人新增指标或让 LLM 参与过滤条件拼装，
就会触发静默错误——正是这个项目一直在防的那类问题。

**建议**：`status_groups` 改成 `{"<列名>": {"<组名>": [...]}}`，lint 校验
`filters` 里的 `{status:X}` 的列必须与分组所在列一致；或至少在组名上加表/列前缀。

---

## 四、文档优点（值得保留）

1. **§0 的"文章给了入口不给方案"判断很准**，避免了照抄 GitHub 清单。
2. **§1.3"工具不是模型执行的"** 是全篇最有价值的一句，直接推出"权限/沙箱/幂等落在 L5+Runtime"。
3. **§2.4 用数据决定是否放宽步数**（撞上限 >10% 才调 4 步）是好纪律。
4. **§3 多智能体判断标准可操作**（工具重叠 >10 或任务域分立可并行），不是"看情况"。
5. **§5 验收清单可直接执行**——我核对过，5 条命令全部存在且能跑。
6. **"不要做的事"四条**，尤其"不要拿 200 题自测集对外承诺准确率"，是自我约束的好范例。

---

## 五、修正后的优先级建议

| 优先级 | 事项 | 理由 |
|---|---|---|
| **P0-new** | catalog 新鲜度校验/自动重建 | 实测已过期（2 处枚举与真实库冲突），且是 nl2s 的事实源 |
| **P0-1** | `E2S_PROTECTED_TABLES`（文档原案） | `drop_and_create` 无保护；`03_dim_product` 承载 stock-flow 状态 |
| **P0-2** | 真实问法集 + pass^k（文档原案） | 现在没有可信对外基线，只有自测回归集 |
| **P1-new** | `status_groups` 加列绑定 + lint 校验 | 潜在静默错误，修复成本低 |
| **P1-1** | observation 按声明投影（文档原案） | 实测 kb 在循环里完全不可见 |
| **P1-2** | validate 统一（文档原案） | 两套参数校验，行为会漂移 |
| **P1-3** | 业务词外置（文档原案） | 换业务要改 7 处 |
| P2 | MCP / 可观测 | 当前规模不急，先把 P0/P1 清完 |

**文档需要修订的地方**：§1.2 的 14/46 两处数字、§2.3 的 1753 与"20%"、
§2.6 的"模糊 0.82"（已删，必须改，否则会被重新加回来）、§2.6 的 27 倍。

---

## 六、一句话结论

**文档的"该做什么"基本正确且可执行；"现在做到哪了"不准（6 处数字漂移、8 条路线 6 条未开工）；
而它漏掉的 catalog 过期问题，比它列出的 R1 更该先修。**
