# NL2S 语义层 / 可迁移性审查报告

- 审查对象：`plugins/nl2s/`（v1.2.0，`plugin.py:26`）全部 `.py` + `data/semantics/*.json` + `data/catalog/*/_index.json` + `plugins/nl2s/tests/` + `docs/接入新库.md` + 根 `README.md`「换业务只改配置」声明
- 审查方式：只读源码 + 确定性/DB 实测（**全程未调用 LLM**，未读取/输出任何密钥值）
- 审查时间：2026-11-21
- 基线：db 组 35/35 已由验收经理确认；本报告单独复跑 `selftest_metrics`（55 条）、`selftest_guard`（35 条）、`selftest_selector`（14 题）、`semantics_lint`（2 个配置）

---

## 0. 总体结论

**一句话：语义层引擎（匹配/渲染/执行）确实做到了配置化，`demo_aftersale` 指标路径可零代码跑通且数值与手算一致；但「零代码改动」只在指标快路径成立，LLM 回退路径、表命名约定、lint 校验与截断/空值语义仍存在代码级耦合和静默错误，其中 3 类会直接给出「看起来正确的错数字」。**

分层判定：

| 层 | 可迁移性 | 证据 |
|---|---|---|
| 指标/维度/过滤/状态组/数据源/时间列定义 | ✅ 完全配置化，代码里**没有**任何城市/品牌/状态枚举值列表 | `data/semantics/excel_import.json`、`demo_aftersale.json`；`metrics.py:274-285` 从 `source` 读取表/别名/时间列 |
| 指标快路径（`metrics.try_answer` + `render`） | ✅ 通用，售后库实测 5 指标全对 | 见 §2.1 |
| 实体守卫 / 时间解析 / 指标匹配规则 | ⚠️ 通用骨架 + 中文业务词表/1 字漏检/时间表达漏网 | 见 §1、§4 |
| LLM 回退 prompt / SQL_SYSTEM | ❌ 写死订单域示例与规则（`order_time`、`brand/Apple`、`channel/pay_channel`、分类 `parent_id` 递归） | `prompt_builder.py:63-87`、`plugin.py:34-38`；demo_aftersale prompt 实测含这些词 |
| 选表外键补全 / JOIN 提示 | ❌ 硬绑定「`NN_dim_xxx` / `NN_fact_xxx` + 主键 `<名>_id`」表命名约定 | `selector.py:22,309-312`、`prompt_builder.py:315,410`；合成 `orders/customers` 实测降级 |
| 口径一致性（语义层 vs LLM 路径） | ❌ 口径在 7 个资产里重复，语义配置**不注入** LLM prompt | `build_prompt` 签名无 sem 参数；见 §3.1 |
| 扩展新指标类型（季度/极值/占比） | ❌ 需要改代码（明确拒绝回退 LLM，不是静默错） | `metrics.py:45-51`、`389-427`；见 §5 |

关键数字（本报告实测）：

- `selftest_metrics`：**55 条用例，失败 0**；`selftest_guard`：**35 条，失败 0**；`selftest_selector`：**Top1/Top3 = 14/14，prompt 最大 2000 字符、超限 0 题**；`semantics_lint`：**2 个配置 0 错误 0 提醒**。
- `demo_aftersale`（与订单库无任何表结构关系）指标路径：工单量 12 / 完结工单量 10 / 平均处理时长 162.3 / 满意度 3.99 / 完结率 83.33%，与独立黄金 SQL 全部一致；`plugin.run` 全链路 `path=metric` 成功，**零代码改动**。
- 代码内可执行业务耦合点：**22 处，分布 6 个 `.py` + `manifest.json`**；业务词/枚举值列表 **0 个**（全部在配置/数据）；两套噪音词表 **166 vs 189 分支，已漂移**。
- 复现出的静默错误 **15 类**（§4 的 S1–S15，均用确定性输入实测），其中 P0 级 5 类（§6）。

---

## 1. 业务硬编码量化

### 1.1 明确「合理的配置数据」（不算代码硬编码）

| 资产 | 内容 | 判定 |
|---|---|---|
| `data/semantics/excel_import.json` | 8 指标 / 8 维度 / 5 状态组；20 城市、18 省份、6 渠道、6 状态、4 会员等级、18 品牌、20 分类 | ✅ 业务数据，应在配置 |
| `data/semantics/demo_aftersale.json` | 5 指标 / 6 维度 / 2 状态组（closed/open）；团队/客服/渠道/优先级/状态取值 | ✅ 业务数据，应在配置 |
| `data/semantics/_template.json` | 模板（复制后改 `db`/`source`/`joins`/`metrics`） | ✅ 模板 |
| `data/catalog/excel_import/_glossary.json` | 11 条业务术语/公式 | ✅ 数据（但造成口径重复，见 §3.1） |
| `data/faq/excel_import/*.md` | 3 份口径/字段/防错 FAQ | ✅ 数据（同上） |
| `data/catalog/*/_index.json`、单表 `.md` | 表结构/取值样本 | ✅ e2s 生成的数据 |

结论：**代码里没有任何「城市/品牌/状态值」枚举数组**，这一点是达标的（对比：订单表名/列名虽然出现在注释/docstring，但不是运行时数据源）。

### 1.2 代码里不该有的硬编码（可执行、影响运行时）

| # | 位置 | 内容 | 是否运行期生效 | 影响 |
|---|---|---|---|---|
| 1 | `plugin.py:34-38` | `SQL_SYSTEM`：「统计一级/二级分类…用 WITH RECURSIVE 沿 `parent_id` 递归上卷」「只 JOIN 一次 parent…商品/订单」 | 是（每次 LLM 生成/纠错都发送） | 售后/工单/任意非商品域收到商品分类递归指令 → 误导 |
| 2 | `prompt_builder.py:63-64` | 规则 4 示例「`alipay / completed / 深圳`」 | 是（每次 prompt） | 通用 prompt 写死渠道/状态/城市样例 |
| 3 | `prompt_builder.py:64-65` | 「苹果」→ `brand='Apple'` | 是 | 写死品牌字段 |
| 4 | `prompt_builder.py:66-67` | 「负面情感」→ `sentiment='negative'`、`installments` | 是 | 写死评价/分期字段 |
| 5 | `prompt_builder.py:70` | 规则 6「金额用 SUM()」 | 是 | 未区分实付/GMV（口径混用风险，§4-S5） |
| 6 | `prompt_builder.py:72` | 规则 7「时间过滤用 **order_time / pay_time** 等 DATETIME 字段」 | 是 | 售后库时间列是 `created_at`，prompt 直接给错列名示例 |
| 7 | `prompt_builder.py:74-77` | 规则 9 反例/正例 `GROUP BY brand` | 是 | 写死品牌维度 |
| 8 | `prompt_builder.py:78-82` | 规则 10「渠道在订单表叫 channel、支付表叫 pay_channel」「优先订单表」 | 是 | 写死订单/支付表语义 |
| 9 | `prompt_builder.py:83-84` | 规则 11「问各渠道订单数只需要订单表…商品表/客户表」 | 是 | 写死订单域 |
| 10 | `empty_repair.py:240-260` | 空结果/覆盖率重写模板示例「苹果手机」「MacBook」「商品/品牌/客户」 | 是（触发时） | 写死电商实体示例 |
| 11 | `metrics.py:239-254` | `_LEFTOVER_NOISE_RX`：166 分支中文噪音表，含 36 个业务域词（订单/商品/客户/会员/退款/售后/品牌/城市/渠道/销售额…） | 是 | 语言/业务词表写死；新增业务域词需改代码 |
| 12 | `empty_repair.py:266-283` | `_Q_NOISE_RX`：189 分支（与 #11 本应同表，已漂移，§3.5） | 是 | 同上，且两份口径不一致 |
| 13 | `metrics.py:226` | 城市/省份消歧硬编码维度 key：`d2["key"]=="city" and d["key"]=="province"` | 是 | 新库若把该维度命名为 `city_name`/`prov` 则消歧规则失效 |
| 14 | `metrics.py:351` | `detect_time(..., column="o.order_time")` 默认参数 | 是（调用方目前都显式传，但默认值是订单专属） | 任何漏传列名的调用会拼出 `o.order_time` |
| 15 | `selector.py:22` | `_TABLE_RE = r"^\d+_(?:dim|fact)_(.+)$"` | 是 | 表名不符合 `NN_dim/fact_*` → 无法推导外键主键 |
| 16 | `selector.py:309-312` | `fk_col_for`=「表名去掉 `NN_dim_` + `_id`」 | 是 | `orders` → `""`，外键补全全失效（实测） |
| 17 | `prompt_builder.py:315` | `_edges` 正则只认 `[0-9]{2}_[a-z_]+\.[a-z_]+` | 是 | 非约定命名 → JOIN 断边分析为空 |
| 18 | `prompt_builder.py:410` | `_filter_hints` 同款正则 | 是 | 非约定命名 → JOIN 提示被**静默丢弃**（实测返回 `[]`） |
| 19 | `semantics_lint.py:108` | 维度 key `"month"` 特例豁免取值字典检查 | 是 | 新库月份维度若叫 `yue`/`month_id` 会被误报 warn |
| 20 | `plugin.py:153` | 报错 hint 示例「例如 excel_import」 | 是（错误提示） | 默认库名写死 |
| 21 | `manifest.json:11,29-32` | 参数 desc/示例 `excel_import`、`每个城市的订单数` | 是（契约元数据） | 默认库/示例写死 |
| 22 | `cli.py:5` | 用法示例 `{"db":"excel_import"}` | 否（docstring） | 文档耦合 |

辅助统计（`Select-String` 命中行数，含注释）：

| 词 | 命中行 | 文件数 |
|---|---|---|
| `paid_amount` | 31 | 7（semantics/glossary/2×FAQ/selftest/eval/docs） |
| `is_deleted` | 14 | 6 |
| `line_amount` | 13 | 6 |
| `order_status` | 14 | 5 |
| `excel_import`（nl2s 代码内） | 8 行 | 6 文件（多为注释/示例） |

### 1.3 时间基准 / 默认库名专项

- ✅ 正向：时间基准已配置化——`metrics._source`（`metrics.py:274-285`）+ `anchor`（`318-342`）从 `source.table/time_column` 取 `MAX()`，并带 catalog 版本失效；实测 demo_aftersale 用 `created_at` 得到 `2026-03-06` 基准（§2.1），不是 `CURDATE()`。
- ⚠️ 反向：时间语义仍有 4 处代码/文案副本：
  1. `metrics.py:345-385` `detect_time`（唯一执行器）；
  2. `plugin.py:37-38` `SQL_SYSTEM` 又教一遍「相对时间以数据 MAX 为基准」；
  3. `prompt_builder.py:72` 规则 7 却写死 `order_time / pay_time`（与 #2 冲突场景：时间列不是这两个）；
  4. `data/faq/excel_import/faq_防错.md` 相对时间 FAQ（数据，但对 excel_import 专属）。
- 默认库名：`plugin.py:153`、`manifest.json:11,29-32`、`cli.py:5`、`docs/接入新库.md:148`（`PLATFORM_DEFAULT_DB=excel_import` 示例）、`platform_app/server.py:344`（范围外但同源）。

---

## 2. 可迁移性实测（demo_aftersale，零代码改动）

### 2.1 指标路径 + 全链路实测

命令（Python 只读执行，未调 LLM）：

```powershell
cd E:\dify实战\agent-plugins
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
$env:PYTHONIOENCODING="utf-8"
& $PY -m plugins.nl2s.semantics_lint        # → 0 错误 0 提醒
# 另用 stdin 脚本跑 metrics.try_answer / guard / db.execute / plugin.run
```

`metrics.try_answer` + 独立黄金 SQL 对照（均直接读 `demo_aftersale`）：

| 问题 | 命中指标 | 语义层 SQL 关键部分 | 实测值 | 独立黄金 SQL 值 |
|---|---|---|---|---|
| 工单量是多少 | `ticket_count` | `COUNT(DISTINCT t.ticket_id)` | 12 | 12 |
| 完结工单量是多少 | `closed_count` | `COUNT(DISTINCT CASE WHEN status='closed' …)` | 10 | 10 |
| 平均处理时长是多少 | `avg_handle` | `ROUND(AVG(handle_minutes),2)`, `status IN ('closed')` | 162.3 | 162.3 |
| 满意度均值是多少 | `csat` | `ROUND(AVG(satisfaction),2)`, `satisfaction IS NOT NULL` | 3.99 | 3.99 |
| 完结率是多少 | `close_rate` | `AVG(CASE WHEN closed…)*100` | 83.33 | 83.33 |
| 各团队的工单量 | `ticket_count × team` | `JOIN 01_dim_agent` + `GROUP BY a.team` | 售后一组 6 / 售后二组 6 | 同左 |
| 各渠道的工单量 | `ticket_count × channel` | `JOIN 02_dim_channel` | 在线客服 5 / 电话热线 5 / 邮件 2 | 同左 |
| 售后一组的工单量 | `ticket_count` filter `team=售后一组` | `WHERE a.team='售后一组'` | 6 | 6 |
| high 优先级的工单量 | `ticket_count` filter `priority=high` | `WHERE t.priority='high'` | 4 | 4 |
| 上个月的工单量 | `ticket_count` time=上月 | `created_at >= '2026-02-01' < '2026-03-01'`（基于 MAX(created_at)=2026-03-06） | 0 | 0（该月无工单） |
| 最近7天的工单量 | `ticket_count` time=最近7天 | `created_at >= '2026-02-28' < '2026-03-07'` | 12 | 12 |

`plugin.run` 全链路（`dry_run=false`，指标路径不触发 LLM）：

```
Q: 工单量是多少        ok=True path=metric metric=ticket_count rows=[{'value': 12}]  stages={'metric_ms': 983}
Q: 各团队的工单量      ok=True path=metric rows=[{'team':'售后一组','value':6},{'team':'售后二组','value':6}]
Q: 完结率是多少        ok=True path=metric rows=[{'value': 83.33}]
Q: 各客服的满意度均值  ok=True path=metric rows=[张伟4.57/王强4.2/李娜3.77/赵敏3.43]
Q: 最近7天的工单量     ok=True path=metric rows=[{'value': 12}]
Q: 售后一组的平均处理时长 ok=True path=metric rows=[{'value': 246.6}]
```

（首个查询 983ms 是 `anchor()` 首次 `MAX(created_at)` + 建连；热路径 1~10ms。）

**判定：语义配置级零代码改动成立**——`docs/接入新库.md:92-125` 与根 `README.md:341-342` 的声明在指标快路径上被本次实测复现；`semantics_lint --db demo_aftersale` 结果 `[ OK ] demo_aftersale.json`。

### 2.2 仍需改代码的点（同一次演练暴露）

1. **LLM 回退 prompt 仍是订单模板**：对 demo_aftersale 的 `最近7天的工单量` 实际 `build_prompt` 输出 1918 字符，其中：
   - `prompt 含 order_time -> True`、`含 pay_time -> True`、`含 pay_channel -> True`、`含 brand -> True`；而该库真实时间列 `created_at`、没有 brand/pay_channel。
   - `plugin.SQL_SYSTEM 含 parent_id -> True`、`含 一级/二级分类 -> True`。
   即：指标层听不懂的问题回退 LLM 时，模型仍被喂订单/商品域规则。
2. **prompt 预算把辅助表挤掉且 JOIN 提示归零**：demo_aftersale 三张表仅 238/215/616 字节，`selector` 选表 `['03_fact_ticket','01_dim_agent','02_dim_channel']`，但实测：

   ```
   Q: 各团队的工单量 -> mode=full kept=['03_fact_ticket'] dropped=['01_dim_agent','02_dim_channel']
                        chars=1917 join_hints_used=[]
   Q: 每个客服的平均处理时长 -> kept=['03_fact_ticket'] dropped=['01_dim_agent','02_dim_channel']
   Q: 每个渠道的满意度均值   -> kept=['03_fact_ticket'] dropped=['02_dim_channel','01_dim_agent']
   ```

   原因量化：`INSTRUCTION` 1115 字符 → 完整 header 1191 字符 → 预算 2000 下只剩 746 字符；三张表全文（含标签）放不下，且 `join_hints` 随被丢的表一起被过滤为空。**LLM 路径在新业务域上「看不见」维表，无法 `GROUP BY a.team`。**（对比：`COMPACT_INSTRUCTION` 只有 177 字符，但只在最终兜底才用。）
3. **表命名约定**：demo_aftersale 是 e2s 按 `NN_dim/fact_*` 规范生成的，所以能补外键；若接入客户自有命名（如 `orders`），外键/JOIN 提示全部失效（§2.3 实测）。
4. **评测资产业务专属**：`selftest_metrics.py:28,62-73`（`DB="excel_import"` + 黄金值）、`eval_metrics_200.py:38-39`（DB/PAID/SCENARIOS）、`selftest_selector.py:16,21-32` 必须按新库重算——文档 `docs/接入新库.md:180-181` 已声明，但「零代码改动」不含测试资产。
5. FAQ/glossary 缺失：demo_aftersale `selector.load_glossary(...) = 0 条`、无 `data/faq/demo_aftersale/` → FAQ 层 `layer=empty` 降级（不报错，但 LLM 路径拿不到售后口径知识）。

### 2.3 表命名约定实测（合成索引，未落盘）

```python
idx = {"tables":[{"name":"orders",...},{"name":"customers",...}]}
selector.select_tables_detail("每个客户的订单数", idx, relations={})
# → tables: ['orders']  fk_added: []  join_hints: []  top_score: 2.97
selector.fk_col_for('orders')      # → ''
selector.fk_col_for('04_fact_order')  # → 'order_id'
prompt_builder._filter_hints(['orders.id = customers.id'], {'orders','customers'})  # → []
prompt_builder._filter_hints(['05_fact_order_item.order_id = 04_fact_order.order_id'], …)  # → 保留
```

结论：接入非 e2s 命名规范的库（真实客户库常见）时，选表仍能工作，但**外键补全、JOIN 提示、断边分析全部静默失效**，而 `docs/接入新库.md` 未声明「表名必须符合 `NN_dim/fact_*`」这一前提。

---

## 3. 冗余清单

### 3.1 口径定义重复（最严重的一类冗余）

同一句「销售额 = SUM(paid_amount)，is_deleted=0，status IN (completed/shipped/refunded)」出现在 **7 个资产**：

| 位置 | 形态 |
|---|---|
| `data/semantics/excel_import.json:250-285` | `expr` + `filters`（指标快路径唯一执行源） |
| `data/catalog/excel_import/_glossary.json:39` | formula 文本 |
| `data/faq/excel_import/faq_口径.md`「销售额怎么算」 | FAQ 答/禁用 |
| `data/faq/excel_import/faq_字段语义.md`「算销售额该用哪个金额字段」 | FAQ 字段选择 |
| `data/faq/excel_import/faq_防错.md`「成交订单/有效订单」 | 状态口径 |
| `plugins/nl2s/tests/selftest_metrics.py:15-17,62-73` | 黄金值注释/常量 |
| `plugins/nl2s/tests/eval_metrics_200.py:39,44-46,…` | `PAID` 常量 + 独立黄金 SQL（同一过滤串在 SCENARIOS 内重复 8 次） |
| `docs/接入新库.md`（口径规则） + 根 `README.md` | 文档 |

实测计数：`paid_amount` 31 行/7 文件、`is_deleted` 14 行/6 文件、`line_amount` 13 行/6 文件、`order_status` 14 行/5 文件。

更关键的是：**语义配置从不注入 LLM prompt**——`prompt_builder.build_prompt(question, selected_tables_md, catalog_dir, db, max_rows, max_chars, glossary_hits, join_hints)` 没有 `sem` 参数（`prompt_builder.py:179-181`），`plugin.run_prompt`（`plugin.py:91-97`）也只传 catalog 表结构 + glossary/FAQ。于是：
- 指标路径用 semantics JSON 的口径；
- LLM 回退路径用 `_glossary.json` / FAQ md 的**另一份口径副本**。
- 改口径只改 semantics（文档承诺的工作量）时，两条路径会给出不同的数——这正是 `metrics.py` 模块注释第 6-8 行记录的「19114 vs 15284」事故模式；`faq_口径.md` 自己也引用了这次事故。

### 3.2 术语/同义词匹配三套实现

| 实现 | 位置 | 算法 | 术语表来源 |
|---|---|---|---|
| 指标匹配 | `metrics.py:106-125` | 同义词按长度最长子串命中，并列 → 歧义 skip | `data/semantics/*.json` `metrics[].synonyms` |
| catalog 术语加权 | `selector.py:214-226` | `t.lower() in question`，命中给表 +100 | `data/catalog/<db>/_glossary.json` |
| FAQ 精确层 | `faq.py:211-232` | 触发核心子串 + token 命中率 | `data/faq/<db>/*.md` 变体 |

同一术语在 3 处各写一遍（如「客单价/平均订单金额/单均金额」同时出现在 `excel_import.json:382-386`、`_glossary.json:4-8`、`faq_口径.md` 第一条）。三套匹配互不知情，唯一联动是 `plugin.py:230-236` 把 FAQ hits 追加进 `glossary_hits` 通道并按 term 去重（`faq.py:395-398`）。

### 3.3 时间解析/时间基准 4 份

1. `metrics.py:318-385`（实际执行器：`anchor` + `detect_time`）
2. `plugin.py:37-38` `SQL_SYSTEM` 相对时间规则（发给模型）
3. `prompt_builder.py:72` 规则 7（写死 `order_time/pay_time`）
4. `data/faq/excel_import/faq_防错.md` 相对时间 FAQ（数据副本）

### 3.4 SQL/辅助函数重复

| 重复点 | A | B |
|---|---|---|
| SQL 清洗 `_clean_sql_reply` | `plugin.py:101-110` | `empty_repair.py:226-233`（注释称「同逻辑，独立实现」） |
| 字面量剥离 | `guard.py:172-216` `_scan(...,"blank")` | `columns.py:121-141` `_strip_literals` |
| FROM/JOIN 解析 | `guard.py:60-61,114-130` `table_refs` | `columns.py:33-35,87-118` `check_tables` |
| 03_表间关系.md 解析 | `selector.py:134-156` `load_relations` | `columns.py:283-293` `check_joins` 直接重读文件 |
| catalog md 列解析 | `columns.py:49-61` | `semantics_lint.py:35-47`、`colindex.py:106-143`、`empty_repair.py:159-172`（共 4 份） |
| tokenizer（中文 1/2-gram） | `selector.py:25-36` | `faq.py:116-128` |
| 表命名约定正则 | `selector.py:22` | `prompt_builder.py:315`、`410`（共 3 份） |
| 空结果重写/SQL 片段 | `metrics.render`（`metrics.py:389-427`） | `empty_repair.distinct_values`（`empty_repair.py:208-222`）自拼 SELECT |

### 3.5 噪音词表两份且已漂移（与注释承诺相反）

- `metrics.py:238-254` 注释：「与 `empty_repair.suspicious_total` 保持同一张（…改动两处请同步）」；
- `empty_repair.py:266-283` 注释：「与 `metrics._LEFTOVER_NOISE_RX` 同一张表」。

实测（直接读两个正则的 pattern）：

```
metrics._LEFTOVER_NOISE_RX 分支数: 166 字符数: 492
empty_repair._Q_NOISE_RX   分支数: 189 字符数: 562
两表完全相同? False
只在 empty_repair 的分支: ['低于','高于','大于','小于','不超过','超过','至少','至多',
 '不少于','不多于','以下','以上','之间','上旬','中旬','下旬','年初','年中','年底','年','下的','号']
```

→ 两份词表已不同步 23 个分支；`metrics` 路径遇到「高于/至少/以上」等比较词时守卫行为与 `empty_repair` 的 `suspicious_total` 判定不一致。

### 3.6 guard 与 columns 职责重叠

- **都在解析 FROM/JOIN**：`guard.table_refs`（`guard.py:114-130`）与 `columns.check_tables`（`columns.py:87-118`，`_FROM_RE:33-35`）；实测同一 SQL 解析结果一致。
- **表级白名单是「有实现、无调用」**：`guard.check_scope(allowed_tables=…)`（`guard.py:133-153`）全仓仅 `api.py:25-32` 透传，`plugin.py:291-292` / 平台 `server.py:425` 只传 `allowed_dbs`；真正的表存在性校验由 `columns.check_tables` 对 catalog 完成。即两套表校验职责实际只启用了一套，另一套是死能力。
- **误报风险**：`columns.check_columns` 只把 `selector` 选中的 `tables` 载入 `cols_by_table`（`columns.py:175-181`，`plugin.py:311`）。当 SQL 合法地 JOIN 了「真实但未被选中的表」（如 `JOIN 03_dim_product x`）时：
  ```
  check_columns("SELECT o.order_id, x.brand FROM 04_fact_order o JOIN 03_dim_product x …",
                tables=["04_fact_order"])
  → (['别名 x 未定义（FROM/JOIN 里没有它，也不是表名）'], …)
  ```
  属**误杀**，会消耗唯一 1 次纠错预算并给出错误纠错方向。
- **安全边界职责**：`guard` = 单 SELECT/黑名单/库白名单/LIMIT；`columns` = 表/列/JOIN 真实性。当前分工成立，但 #2 的 `allowed_tables` 与列校验的 `tables` 应统一来源。

---

## 4. 静默错误风险（全部可用确定性输入复现）

> 下表全部来自本次只读实测；`sql`/值均为实际返回。

| # | 输入 | 实际行为 | 期望 | 代码位置 |
|---|---|---|---|---|
| S1 | `最近3个月的销售额` | `metric=paid_sales, time=None`，返回**全时段** 31269.7 | skip 或最近 3 个月 | `metrics.py:45-47`（只列中文数词「近三个月」）、`366-385` |
| S2 | `最近一周的销售额` | 同上，全时段 31269.7（`本周/上周`在拒绝表，`最近一周`不在） | skip | 同上 |
| S3 | `2026年的销售额` / `2026-01的销售额` / `月份是2026-01的销售额` | 均无时间过滤，返回全时段 31269.7（后两者实体守卫也放行） | 时间过滤或 skip | `metrics.py:355-385`（只认 `2026年1月` 形态）；`_TIME_UNSUPPORTED` 无「年份/ISO 日期」 |
| S4 | `北京和上海的销售额` | SQL `… AND receiver_city='北京' AND receiver_city='上海'` → **0.0** | `IN ('北京','上海')` 或 skip | `metrics.py:210-232`（同维度多值不过滤为 IN）、`407-408` |
| S5 | `cancelled 的销售额` | SQL `order_status IN ('completed','shipped','refunded') AND order_status='cancelled'` → **0.0**（口径自相矛盾） | skip（该口径不含 cancelled） | `metrics.py:406-408`、`509-514`；指标 filters 与维度取值不做一致性检查 |
| S6 | `高优先级的工单量`（demo_aftersale） | 无 filter，返回**全库 12**（真实 high=4） | filter `priority='high'` 或 skip | `metrics.py:534-538`：`if len(left) >= 2`；中文「高」被剥剩 1 字绕过守卫；维度 values 是英文 `high` 而问题用中文 |
| S7 | `A 品牌的销售额` / `X 的销售额` | 无 filter，返回全库 31269.7 | skip | 同 S6（1 字实体词漏检） |
| S8 | `plugin.run({"db":"excel_import","question":"各渠道的销售额","max_rows":2})` | `ok=True`，rows 只有 2 个渠道（真实 6 个），返回结构无 `truncated`/`limit` 字段 | 标记截断或返回全部 | `metrics.py:416-427`（无 前N 不写 LIMIT）；`guard` 补 `LIMIT 100`；`plugin.py:169-194` 无截断标记；`db.py:290-298` `fetchmany` 再钳一刀 |
| S9 | `南宁的客单价` / `南宁的销售额` | `rows=[{'value': None}]`（比值空集）/ `[{'value': 0.0}]`，均 `ok=True` | 标记「无数据/分母为 0」 | `metrics.py:387`（NULLIF、比率不带 COALESCE）、`261`（求和 COALESCE→0） |
| S10 | `6月工单量`（demo_aftersale） | 裸月份按「锚点前最近的 6 月」推成 `2025-06`，返回 **0** 且 `ok=True` | 显式标注年份推断或 skip | `metrics.py:378-384` |
| S11 | 列名幻觉检查漏洞：`SELECT 09_fact_review.fake_col FROM 09_fact_review`，选中表 `['04_fact_order']` | `check_tables=[]`、`check_columns=[]`（全放过） | 报「09_fact_review 没有 fake_col」 | `columns.py:168-219`（cols_by_table 只来自传入 tables；`199-217` 对 catalog 已知表名直接跳过）；`plugin.py:311` |
| S12 | 语义配置坏而 lint 通过（4 类，见 §4.1） | 运行期 1146/1064，指标快路径异常 → **静默回退 LLM**（口径切换，无用户提示） | lint 拦截 | `plugin.py:165-197`；`semantics_lint.py:50-59,137-145,32`；`metrics.py:102` |
| S13 | 语义 JSON 损坏/缺失（`load` 捕获 `OSError/ValueError` 返回 `None`） | 指标路径静默关闭，直接走 LLM | 至少打一次告警 | `metrics.py:73-92` |
| S14 | `source`/时间列/权限导致 `MAX()` 失败（`anchor` 吞异常） | 时间基准静默退回 `datetime.now()`（实测 `2026-11-21 12:47`），不是数据截止日 | 明确降级/告警 | `metrics.py:328-342` |
| S15 | 指标 SQL guard 不过或执行报错 | 静默回退 LLM（trace 里才有记录） | 返回口径错误提示或降级标记 | `plugin.py:165-197` |

### 4.1 lint 放过的 4 类坏配置（本次内存构造，未落盘，对照组 0 错误）

```
[原始] errors=0 warns=0
[joins 引用不存在的表]            errors=0 warns=0   → 运行期 (1146, "Table 'demo_aftersale.no_such_agent' doesn't exist")
[维度 expr 别名拼错 p.team]       errors=0 warns=0   → check_refs 对未知别名直接 continue
[状态组大写 {status:CLOSED}]      errors=0 warns=0   → 运行期 (1064) SQL 语法错，占位符原样留在 SQL 里
[占位符拼写错 {status_group:closed}] errors=0 warns=0 → 运行期 (1064)
```

证据：`semantics_lint.py:32` `_PH_RE` 接受任意 `{status:[^{}]+}`；`metrics.py:102` `_resolve_filter` 只替换 `[a-z_]+`；`semantics_lint.py:50-59` `_aliases` 不校验 join 表是否存在；`137-145` 对未知别名 `continue`。

### 4.2 已被正确处理的风险（正向确认）

- **跨库同义歧义**：`metrics.candidates`（`metrics.py:447-460`）+ 平台澄清（`server.py:508-545`）。实测 `工单量是多少` → 候选 `demo_aftersale:ticket_count(matched_len=3)`、`excel_import:order_count(matched_len=2)` → 交用户选择，不猜。
- **虚构实体**（≥2 字）：`iPhone 卖了多少件`、`每个门店的销售额`、`各个快递公司发货了多少单` 都能 skip（`selftest_metrics` 55/55 覆盖）。
- **指标口径分离**：`paid_sales` 与 `gmv` 是两个独立指标，模块注释与 `data/semantics/excel_import.json:286-321` 明确禁止混用；指标路径实测 `销售额=31269.7`、`GMV=32439.7` 不同值。
- **安全**：`selftest_guard` 35/35（多语句/OUTFILE/系统库/写操作/SLEEP 等）；库白名单 `guard.py:133-153` + 只读会话 `db.py:256-276`。

---

## 5. 扩展性：新增 X 要改哪些文件

| 扩展动作 | 需要的改动 | 是否配置化 |
|---|---|---|
| 新增指标（求和/计数/比率/AVG） | 只改 `data/semantics/<db>.json` 的 `metrics[]`（`expr`/`filters`/`dims`/`synonyms`），跑 `python -m plugins.nl2s.semantics_lint --db <db>`；比率由 `metrics.py:132-135` 自动识别（含 `/` 或 `AVG(`） | ✅ 0 代码（demo_aftersale 的 `avg_handle/csat/close_rate` 已在实测中验证） |
| 新增维度 | 只改 `dimensions[]` + 指标 `dims[]`；过滤取值写 `values`；`use` 声明 JOIN | ✅ 0 代码；注意 `semantics_lint.py:108` 对键名 `month` 特例 |
| 新增状态口径 | 只改 `status_groups` + 指标 `{status:xxx}` | ✅ 0 代码 |
| 新增 JOIN / 维表 | 只改 `joins`/`join_order`/维度 `use` | ✅ 0 代码（但 JOIN 提示文本依赖表命名约定，见下） |
| 新增库 | 1) e2s 导入生成 `data/catalog/<db>/`；2) 写 `data/semantics/<db>.json`；3) 只读账号 `GRANT SELECT`；平台经 `metrics.list_dbs()`（`metrics.py:59-70`）自动发现 | ✅ 0 代码，**前提**：表名符合 `NN_dim/fact_*` 且主键 `<名>_id`（`selector.py:22,309-312`、`prompt_builder.py:315,410`）→ 否则需改这 3 个文件；测试黄金值需重写（`selftest_metrics.py:28,62-73`、`eval_metrics_200.py:38-39`） |
| 新库时间列改名 | 改 `source.time_column` + 指标 `time_expr`（`metrics.py:274-285,540-542`） | ✅ 快路径 0 代码；但 LLM 路径 `prompt_builder.py:72` 写死 `order_time/pay_time`，需改 prompt |
| AVG 类型 | 已验证支持（`expr: ROUND(AVG(...),2)`） | ✅ 0 代码 |
| **极值（最高/最低/top1）** | ① `metrics.py:50-51` `_OP_UNSUPPORTED` 含「最大/最小/最高/最低」→ 直接 skip；② `metrics.py:389-427` `render` 无「标量极值/ORDER BY+LIMIT 1」分支；③ `plugin.py:160-197` 指标路径**未调用** `guard.tighten_superlative`（只有 LLM 路径 `plugin.py:290,346` 调） | ❌ 需改 3 个文件 |
| **占比/比例** | `metrics.py:50` 拒绝「占比/比例」；`metrics.py:493` 只对「平均」放行比值指标；`render` 无占比列渲染 | ❌ 需改代码 |
| **季度/同比/环比** | `metrics.py:45-47` `_TIME_UNSUPPORTED` 明确拒绝；`detect_time`（`351-385`）只有月/天/年；`docs/接入新库.md:209` 已声明该限制 | ❌ 需改 `metrics.py`（+文档） |
| 多事实表口径（如退款冲减） | `render` 只支持「单 `base` + `joins`」模型（`metrics.py:404-427`），需要子查询/CTE 扩展 | ❌ 需改代码（`docs/接入新库.md:208` 已声明） |
| 新库口径知识（FAQ/glossary） | 可选数据文件：`data/faq/<db>/*.md`（`faq.py:176-207`）、`_glossary.json`（`selector.py:112-131`） | ✅ 0 代码（数据资产），但当前只能人工写/`faq_import` 生成草稿 |

扩张性总评：**指标/维度/状态/数据源/时间的「定义」100% 配置化；「表达类型」与「结构约定」未配置化。**

---

## 6. P0 / P1 / P2 排序

### P0（会给出「看起来正确的错数字」，迁移前必须修）

**P0-1 时间表达漏网 → 全时段冒充指定区间**
- 证据：`metrics.py:45-47`（`_TIME_UNSUPPORTED` 只有「近三个月/本周/上周…」中文数词）、`metrics.py:366-385`（只解析 `N天`/`N月`/`今年/去年`）；实测 `最近3个月的销售额`、`最近一周的销售额`、`2026年的销售额`、`2026-01的销售额`、`月份是2026-01的销售额` 全部返回全时段 `31269.7`。
- 影响：语义层自己的注释承诺「听不懂的时间必须显式拒绝，否则当全时段返回」，实际漏网；迁移到新库时用户最容易问的「最近 N 个月」直接错。
- 修复：把「最近N个月/近N个月/最近N周/纯年份/ISO 日期/月份是」纳入 `_TIME_UNSUPPORTED` 或解析；为 `selftest_metrics.py` 增加负例。

**P0-2 冲突过滤条件不拒绝：同维度多值 AND、指标口径与取值矛盾 → 静默 0.0**
- 证据：`metrics.py:210-232` `detect_filters` 同维度多值都保留；`metrics.py:407-408` 直接 `AND`；实测 `北京和上海的销售额` → 0.0；`cancelled 的销售额` → `order_status IN(paid 组) AND order_status='cancelled'` → 0.0。
- 影响：用户看到 0，会以为「没有销售/被取消的没金额」，而真实原因是 SQL 自相矛盾；这是最像「正确」的错。
- 修复：同维度多值→`IN (...)`；指标 `filters` 里已约束的维度若被 `values` 过滤，先做口径交集检查（空交集 → skip）。

**P0-3 1 字实体词绕过守卫 → 全库总数冒充实体**
- 证据：`metrics.py:534-538` `if len(left) >= 2 and not _covered_by_dims(...)`；实测 demo_aftersale `高优先级的工单量` → 无 filter 返回全库 **12**（真实 high=4）；`A 品牌的销售额` → 全库 31269.7。根因还包括维度 `values` 是英文（`high/medium/low`）而问题用中文（配置里没有值别名）。
- 影响：新库枚举多为英文/代码值时，中文提问（「高/低/中优先级」「大/小客户」）系统性错；这是迁移最主要的静默误差。
- 修复：`len(left) >= 1` 即判可疑（宁可 skip）；或对单字实体词强制回退；同时在语义配置增加「取值别名」字段（如 `value_aliases: {"high":["高"]}`）让 `detect_filters` 能命中。

**P0-4 指标路径静默截断，无 `truncated` 标记**
- 证据：`metrics.py:416-427`（无「前N」不写 LIMIT，GROUP BY 结果直接 `ORDER BY value DESC`）；`guard` 补 `LIMIT 100`；`db.py:290-298` `fetchmany(max_rows)` 再截；`plugin.py:169-194` 返回结构没有截断字段；实测 `各渠道的销售额` with `max_rows=2` → 只返回 2 个渠道、`ok=True`。
- 影响：分组/明细结果被静默截断，上层把「前 K 个」当全量；`max_rows` 由客户端可控，放大风险。
- 修复：指标路径对分组查询统一 `LIMIT max_rows+1` 并检测超限；响应加 `truncated: bool` / `limit`；`db.execute` 同理。

**P0-5 口径双源：语义配置不注入 LLM prompt，改口径只改一半**
- 证据：`prompt_builder.build_prompt` 无 `sem` 参数（`prompt_builder.py:179-181`）、`plugin.run_prompt`（`plugin.py:91-97`）只传 catalog + glossary/FAQ；口径在 7 个资产重复（§3.1，`paid_amount` 31 行/7 文件）。`faq_口径.md` 自述曾出现「6 月销售额 19114 vs 15284」两数都对但口径错。
- 影响：按 `docs/接入新库.md` 只维护 `data/semantics/*.json` 时，指标路径口径 A、LLM 回退口径 B，同一问题两条路径两个数；迁移后 FAQ/glossary 未同步即触发。
- 修复：让 prompt 从 semantics 生成「指标口径摘要」注入（或 `semantics_lint` 增加 semantics↔glossary↔FAQ 三方一致性校验并把 `_glossary.json`/FAQ 标为语义层产物）。

### P1（明确缺陷/误伤/可诊断性，迁移前应修）

**P1-1 LLM prompt/SQL_SYSTEM 写死订单域规则** — `prompt_builder.py:63-72,74-87`、`plugin.py:34-38`；实测 demo_aftersale prompt 含 `order_time/pay_time/pay_channel/brand/苹果`、SQL_SYSTEM 含 `parent_id` 分类递归。影响：指标层 skip 后回退 LLM 被误导（新库时间列 `created_at` 与规则冲突）。修复：规则示例参数化（用 `source.time_column`/catalog 真实字段），商品分类递归规则只在配置声明分类层级时加入。

**P1-2 表命名约定硬耦合，非 e2s 命名库的 JOIN 能力静默丢失** — `selector.py:22,309-312`、`prompt_builder.py:315,410`；实测合成 `orders/customers`：`fk_added=[]`、`join_hints=[]`、`_filter_hints` 返回 `[]`。影响：真实客户库（表名 `orders/customers`）无法外键补全/JOIN 提示，LLM 易编 JOIN。修复：从 catalog `_index.json`/`00_表间关系.md` 读 PK/FK；`_filter_hints` 改用通用「标识符.标识符」匹配；`docs/接入新库.md` 若保留约定必须显式声明。

**P1-3 prompt 预算被 1115 字固定规则占满，小业务域也丢维表且无告警** — `prompt_builder.py:19-20,59-88,321-403`；实测 demo_aftersale 三表（238/215/616 字节）仍 `kept=['03_fact_ticket']`、`dropped` 2 张、`join_hints_used=[]`；header=1191、剩余预算 746，`COMPACT_INSTRUCTION` 仅 177 字符却只在最终兜底用。影响：LLM 回退路径「各团队/各渠道」看不到维表。修复：预算不足时优先使用 `compact_header`/压缩规则；把 `tables_dropped`/空 `join_hints_used` 写入 trace 告警。

**P1-4 semantics_lint 4 类坏配置全放过，运行时 1146/1064 且静默回退** — `semantics_lint.py:32,50-59,137-145`；`metrics.py:102`；实测（内存构造）`joins` 引用不存在表 / 维度别名拼错 / `{status:CLOSED}` / `{status_group:closed}` 均 0 错误 0 提醒，运行期抛 1146/1064；`plugin.py:165-197` 静默 fallback LLM。影响：「配置校验」是迁移承诺的三条保障之一，实际有洞。修复：joins 表/列校验、别名必须已声明、占位符正则与 `_resolve_filter` 共用同一常量；增加 lint 单测。

**P1-5 列名幻觉检查漏洞：未选中真实表的假列放行** — `columns.py:168-219`（仅加载 `tables` 的列，`199-217` 对 catalog 已知表名跳过）；`plugin.py:311`；实测 `SELECT 09_fact_review.fake_col FROM 09_fact_review`（选中表 `04_fact_order`）`check_columns=[]`。影响：坏 SQL 直接打 MySQL；若假列名恰好存在于该表则结果静默错；唯一 1 次纠错被浪费。修复：列校验用 catalog **全表**列映射（`catalog_tables()` × `table_columns()`），不限于选中表。

**P1-6 比值指标空集返回 NULL、求和空集返回 0，均为 `ok=true` 无空数据标记** — `metrics.py:387`（`NULLIF`，无 COALESCE）、`metrics.py:261`；实测 `南宁的客单价 → {'value': None}`、`南宁的销售额 → 0.0`。影响：上层把 `null`/`0` 当真实业务值展示。修复：返回 `empty: true` / `denominator_zero` 标记，或在 SQL 里用统计行数区分「无数据」与「真 0」。

**P1-7 裸月份年份推断静默 0** — `metrics.py:378-384`；实测 demo_aftersale `6月工单量` → `created_at >= '2025-06-01'`（锚点 2026-03）→ 0，`ok=True`。影响：跨库迁移后「6月」类问法在数据不足一年时静默返回 0。修复：裸露月份不在数据时间范围内时 skip 或标注推断年份。

### P2（冗余/可维护性/低概率风险）

- **P2-1 噪音词表两份已漂移**：`metrics.py:239-254`（166 分支）vs `empty_repair.py:266-283`（189 分支，多 23 个比较词），注释互相声称「同一张表，改动请同步」。修复：抽到共享常量模块（插件内 `_lexicon.py`，避免跨层 import）。
- **P2-2 重复实现 9 类**：`_clean_sql_reply`（`plugin.py:101-110` vs `empty_repair.py:226-233`）、字面量剥离（`guard.py:172-216` vs `columns.py:121-141`）、FROM/JOIN 解析（`guard.py:114-130` vs `columns.py:33-35`）、00 关系文件解析（`selector.py:134-156` vs `columns.py:283-293`）、catalog md 列解析 4 份（`columns.py:49-61`、`semantics_lint.py:35-47`、`colindex.py:106-143`、`empty_repair.py:159-172`）、tokenizer 2 份（`selector.py:25-36` vs `faq.py:116-128`）、命名约定正则 3 份（`selector.py:22`、`prompt_builder.py:315,410`）。修复：合并到 `columns`/新增 `catalog_io.py`。
- **P2-3 guard 的 `allowed_tables` 死能力 + columns 对「真实但未选中表别名」误杀**：`guard.py:133-153`（全仓无调用方，仅 `api.py` 透传）、`columns.py:199-217`；实测 `JOIN 03_dim_product x` 被报「别名 x 未定义」。修复：统一表清单来源；`check_columns` 用全 catalog 表构建 alias map。
- **P2-4 两处时间基准文案重复**：`plugin.py:37-38`、`prompt_builder.py:72` 与 `metrics.detect_time` 语义重复；规则 7 写死的列名与 `source.time_column` 可能冲突（P1-1 的子问题）。
- **P2-5 `各月份的销售额` 按销售额而非月份排序**：`metrics.py:420-421` 固定 `ORDER BY value DESC`，月份趋势乱序（实测 2026-01/02/03/05/04）。修复：维度 key 为 month 时 `ORDER BY` 维度列或提供时间维度排序配置。
- **P2-6 极值/趋势类指标路径不收紧 LIMIT**：`plugin.py:160-197` 指标路径不调用 `guard.tighten_superlative`（仅 LLM 路径 `plugin.py:290,346`）；`metrics.py:50-51` 又拒绝「最高/最低」。未来支持极值时若只改 `_OP_UNSUPPORTED` 会返回多行。
- **P2-7 `detect_time` 默认参数写死订单列**：`metrics.py:351 column="o.order_time"`；当前调用方都传参，属隐藏地雷。
- **P2-8 默认库/示例写死**：`plugin.py:153`、`manifest.json:11,29-32`、`cli.py:5`；`docs/接入新库.md:148` 的 `PLATFORM_DEFAULT_DB=excel_import`。
- **P2-9 测试资产业务专属**：`selftest_metrics.py:28,62-73`、`eval_metrics_200.py:38-39`、`selftest_selector.py:16,21-32`、`selftest_empty_repair.py`/`selftest_faq.py` 等硬编码 `excel_import` 与订单黄金值（文档 `docs/接入新库.md:180-181` 已声明需重算；但「零代码改动」评估应把测试资产单列）。
- **P2-10 死代码**：`plugin.py:441-446` `_execute_safe` 的 `for marker` 三个分支返回完全同值，等价于直接返回 msg。
- **P2-11 `semantics_lint --db` 缺失文件时不报错**：`semantics_lint.py:178-184` 路径不存在时 `lint` 返回「读不了配置」，有错误码，行为可接受；但 `metrics.load` 同场景静默 None（S13）。

---

## 7. 结论与建议优先级

1. **可以对外声称的**：语义层（指标定义/维度/状态/数据源/时间列）确实配置化；`demo_aftersale` 与订单库无表结构关系，指标快路径零代码改动跑通且数值与手算一致（本次实测复现）。「通用的是管线，专属的是口径」在指标路径上成立。
2. **不能对外声称的**：完整 NL2S 链路的「零代码改动」。LLM 回退 prompt、表命名约定、口径多源、截断/空值语义仍有代码级耦合；新业务域里「最近 N 个月」「中文枚举值」「同维度多值」等高频问法会静默错。
3. **上线前最小修复集（建议顺序）**：P0-1 时间漏网 → P0-3 1 字实体/取值别名 → P0-2 冲突过滤 → P0-4 截断标记 → P0-5 口径单源；随后 P1-2 命名约定、P1-4 lint 洞、P1-5 列名校验全表化。
4. **验收建议**：`selftest_metrics` 55 条虽全绿，但没有覆盖 S1/S3/S4/S5/S6/S8/S9 这些静默错误输入；建议把本报告 §4 的 15 条输入补成回归用例（`selftest_metrics`/`selftest_selector` 扩展，黄金值仍独立 SQL）。

---

## 附录 A：本次实际执行命令与结果摘要

```powershell
cd E:\dify实战\agent-plugins
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
$env:PYTHONIOENCODING = "utf-8"

# 1) 语义配置校验
& $PY -m plugins.nl2s.semantics_lint
# [ OK ] demo_aftersale.json   [ OK ] excel_import.json
# 合计：0 个错误，0 个提醒

# 2) 指标语义层自测
& $PY -m plugins.nl2s.tests.selftest_metrics
# 用例 55 条，失败 0 条

# 3) guard 自测
& $PY -m plugins.nl2s.tests.selftest_guard
# 用例 35 条，失败 0 条（README 写的 29 项已过时）

# 4) 选表自测
& $PY -m plugins.nl2s.tests.selftest_selector
# Top1 准确率: 14/14 = 100.0%   Top3 命中率: 14/14 = 100.0%
# prompt 平均字符: 1934   最大: 2000   超 2000: 0 题  选表最慢: 6.09 ms
```

另以 `python -`（stdin 脚本）执行了：demo_aftersale 指标/全链路、excel_import 静默错误探针、columns/lint 洞、噪音词表分支比对、命名约定合成索引等只读测试；未执行任何写 SQL、未调用 LLM、未修改 `.env`。

## 附录 B：本次审查产生的写入

仅写入本报告文件 `results/audit/20261121/03-nl2s-semantics.md`；过程中的临时文件已删除。

---

**声明：本次为只读审查，未改动任何源码、配置或数据（未修改 `plugins/nl2s/` 任何 `.py`、`data/semantics/*.json`、`data/catalog/*`、`data/faq/*`、`.env` 或数据库）；报告中的值均来自实际命令输出。**
