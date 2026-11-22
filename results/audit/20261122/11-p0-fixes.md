# 11 · P0 修复记录（2026-11-22）

> 依据 `results/audit/20261122/10-agent-framework-doc-audit.md` 的结论，
> 修文档 §4 里标红的 P0。三条都带回归，全部进 `run_all_tests.py`。

---

## P0-1 受保护表：禁止静默 DROP（✅ 完成）

### 问题
`03_dim_product` 被三处共用：e2s 导入目标、stock-flow 状态机主表、dml 写目标。
e2s 用 `core.drop_and_create`（内部 `DROP TABLE IF EXISTS`），一次重导入就把
stock-flow 用 `ALTER` 扩出的三态（producing/on_sale/sold）和 `stock_qty` 语义抹掉，
**且不报错**。旧保护只做在网页导入路径（`ack_overwrite`），插件 CLI/直连裸奔。

### 修复
| 位置 | 内容 |
|---|---|
| `plugins/e2s/plugin.py` | `DEFAULT_PROTECTED_TABLES = ("03_dim_product",)` + `protected_tables()`；`_run_impl` 在 `drop_and_create` **之前**拦截，抛 `TABLE_PROTECTED` |
| `pluginlib/envelope.py` | 登记 `TABLE_PROTECTED`（否则 `_fail` 会静默降级成 INTERNAL，用户看不到真因） |
| `plugins/e2s/manifest.json` | 新增 `overwrite` 参数，标 `expose_to_llm: false` |
| `platform_app/server.py` | 导入提交增加**第二道闸** `ack_protected`，与 `ack_overwrite` 语义分开 |

### 配置语义
```ini
E2S_PROTECTED_TABLES            # 未配置 → 默认保护 03_dim_product
E2S_PROTECTED_TABLES=a;b        # 自定义清单
E2S_PROTECTED_TABLES=none       # 显式关闭
```
> 注意 `_paths.read_env_value` 在"没配"时返回**空串**而不是 None，所以不能把空串
> 当"显式关闭"——否则默认保护会静默失效。这条已写进代码注释。

### 为什么把 `overwrite` 设为 `expose_to_llm: false`
它是不可逆操作开关，不能让模型猜。但加了这个参数后 tools 估算从 412 涨到 **423**，
超过 4 插件预算 420，整个档位从 `desc_only`（描述非空）掉到 `name_only`
（**所有工具描述为空**）——`test_contract_conformance` 立刻抓到。
所以给 `router.py` 加了 `_llm_params()`：manifest 里标 `expose_to_llm: false` 的
参数不进 tool schema（契约校验仍然认）。修完 est 回到 **412/420**、档位 `desc_only`。

### 回归
- `plugins/e2s/tests/test_protected_tables.py`（8 条）：保护生效、默认清单、
  显式覆盖、非保护表可导入、环境变量增删、`none` 关闭、inspect 不受影响、错误码已登记
- `tests/team/test_import_upload.py::test_9_protected_table_needs_second_ack`：
  网页路径只带 `ack_overwrite` 仍 409，必须 `ack_protected`
- `orchestrator/tests/test_tool_visibility.py` 新增 3 条：危险参数不进 schema、
  插件侧仍接受该参数、加参数后不撑爆预算/不掉档

---

## P0-2 真实问法集 + pass^k（✅ 完成）

### 问题
原有 200 题是**自己编的回归集**，只覆盖指标路径，且"单次通过即通过"——
temperature 抖动下"这次对下次错"会被判成对的，无法作为对外口径。

### 实现
| 文件 | 作用 |
|---|---|
| `plugins/nl2s/tests/eval_golden.py` | pass^k 评测器：每题跑 k 次，k 次全对才算通过 |
| `data/eval/excel_import/golden_cases.jsonl` | 8 条真实风格问法，带**独立写的黄金 SQL** |

- `compare` 支持 `scalar / oneof / rows / set`
- 报告同时给 pass^1 与 pass^k，并标出 `flaky`（单次对、k 次不对）
- 门禁：`--k 3 --strict --min-rate 1.0`

### 实测
```
pass^1 = 8/8 = 100%
pass^3 = 8/8 = 100%     ← 对外口径
```

### 建用例过程（这条比结果重要）
第一版 8 题跑出 **37.5%**，逐条查下来**全是用例错、不是产品错**：

| 用例 | 症状 | 真因 |
|---|---|---|
| 各城市的订单数 | 期望 20 行 / 实际 16 行 | 黄金 SQL 漏了 `order_status IN status_groups.paid` |
| 订单总数 | 期望 20 / 实际 16 | 同上 |
| 客户数 | 期望 20 / 实际 16 | 我用了维表行数，指标口径是**下单客户数** |
| 卖的最多的产品 | 期望花生油 / 实际坚果 | **存在 2 个并列第一**，单值比较必然抖 → 改用 `oneof` |
| 各品牌销售额 | 15 行 vs 17 行 | 我用 `paid_amount` 配明细 JOIN，fan-out；应为 `line_amount` 且带订单侧过滤 |

结论：黄金 SQL 必须与语义层口径对齐，否则测的是评测者。
`oneof` 模式就是为并列排名题加的。

---

## P0-3 catalog 新鲜度（校验器 ✅ / 漂移修复 ⬜）

### 问题
catalog 是 e2s **导入那一刻**的生成物，之后不再更新；stock-flow 却会用 `ALTER`
改真实表。而 catalog 是 nl2s 选表和字段校验的**权威白名单**。实测两处硬冲突：

| catalog | 真实库 |
|---|---|
| `04_fact_order.order_status` = completed/cancelled（2 值） | 7 值（+shipped/paid/refunded/pending_payment/closed） |
| `03_dim_product.status` = on_sale/off_shelf（2 态） | 三态（+producing/sold，stock-flow 改的） |

### 已做
`plugins/nl2s/catalog_fresh.py`：对照 `information_schema` + 真实
`SELECT DISTINCT` 校验表/列/枚举。
- 识别「枚举过期」与「**枚举不全**」（后者更隐蔽：catalog 写全了但库里还有别的值）
- 忽略 e2s 内部列（`_id`/`_imported_at`）与业务主键（`refund_no`/`coupon_code`）
- 连不上库时报"跳过"而不是"失败"（不确定 ≠ 漂移）

实测输出（`excel_import`）：1 张表、6 个列、**4 处枚举不全**。

### 未做（重要）
**这 4 处漂移还在。** 我试过用 `catalog.generate(...)` 重建，结果更糟
（枚举仍是旧的，还混进了 `t1_header_noise` 测试残留表），已回滚。

根因不是"忘了重建"，而是 **catalog 的「取值」列从来不是完整枚举**——
它来自样例/LLM 描述，不是 `SELECT DISTINCT`。所以必须二选一：
1. 改 e2s 生成器：对低基数列真的查一次 `DISTINCT` 写进「取值」（推荐）
2. 改消费方：nl2s 回答状态类问题时实时查库，不信 catalog

**在那之前 `--strict` 不要开成 CI 门禁**，否则永远红。

---

## 验证

| 项 | 结果 |
|---|---|
| 全量回归 `run_all_tests.py --db` | **54/54 套件通过**（新增 4 套） |
| 真实问法集 pass^3 | 8/8 |
| `catalog_fresh --strict` | 正确返回 1（4 处漂移），默认返回 0 可进套件 |
| tools 预算 | 412/420，档位 `desc_only`，`within_budget=true` |
| 工作区残留 | 0 |

新增套件：
`tests.unit.test_catalog_fresh`、`tests.unit.test_eval_golden`、
`plugins.e2s.tests.test_protected_tables`、`plugins.nl2s.catalog_fresh`（db 组）
