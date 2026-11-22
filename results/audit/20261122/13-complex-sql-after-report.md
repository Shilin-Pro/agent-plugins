# 13 · 复杂查询前后对比与防过拟合评测（2026-11-22）

> 承接 `12-complex-sql-test-report.md`。
> 12 号报告定位了 fanout / 状态口径 / 多表 JOIN 三类缺陷，本轮验证修复效果，
> 并把评测升级为「固定回归集 + 每次新增一批未调参新题」的防过拟合结构。

## 一、结论摘要

| 批次 | 规模 | 通过 | 说明 |
|---|---|---|---|
| **core-20261122（前后对比）** | 63 次 | **62/63 = 98.4%** | 两轮复跑为 61~62，差异来自 cx-12 题面歧义抖动 |
| **fresh-20261122（本轮新增，未调参）** | 24 次 | **22/24 = 91.7%** | 唯一失败是分类树上卷（真实缺陷） |
| **合计** | 87 次 | **84/87 = 96.6%** | 真实 DeepSeek + 真实 MySQL |

**core 批次：51/63 = 81.0% → 62/63 = 98.4%（+17.4pp）。**

| 考点 | 修复前 | 修复后 | 变化 |
|---|---|---|---|
| fanout（JOIN 重复计数） | 6/12 = 50% | **12/12 = 100%** | +50pp |
| multi（多表 JOIN） | 3/6 = 50% | 5/6 = 83% | +33pp |
| tie（并列） | 6/9 = 67% | 9/9 = 100% | +33pp |
| status / window / ratio / empty | 100% | 100% | 保持 |

**配套验证**：全量回归 **58/58 套件通过**；指标 200 题 **100/100 命中、100/100 准确、100/100 正确拒绝**。
延迟 P50 / P95 = 1424ms / 3348ms（修复前 1140ms / 5005ms，P95 明显下降）。

---

## 二、三个真实缺陷（修复明细）

### 2.1 cx-02 的根因不是「模型忽略红线」，而是指标快路径在 fanout

12 号报告把它归因为「模型没有遵守红线」。本轮核对了每次调用的耗时：

| 版本 | 3 次尝试耗时 | 实际路径 |
|---|---|---|
| 修复前 | 2ms / 3ms / 3ms | **指标快路径（0 次 LLM）** |
| 修复后 | 6ms / 3ms / 3ms | 指标快路径（换成 gmv） |

2 毫秒不可能调用 LLM——这条题从来没走过红线注入的那条链路。
根因在语义层配置：`paid_sales` 声明了 `brand` / `category` 维度，
`metrics.render()` 照配置拼出：

```sql
SELECT p.brand, SUM(o.paid_amount)          -- 订单级金额
FROM 04_fact_order o
JOIN 05_fact_order_item oi ON o.order_id=oi.order_id   -- 1:N，订单被复制
JOIN 03_dim_product p ON oi.product_id=p.product_id
GROUP BY p.brand
```

Apple 算出 **14796**，正确值（行金额）**9097**，虚高 63%，能跑、不报错、行数也对。

**修复**（`plugins/nl2s/metrics.py`）：

1. `_fanout_dims()`：检测「表达式聚合基表列（SUM/AVG `o.`）+ 维度需要 JOIN 另一张事实表」；
2. 语义层给 `paid_sales` 配 `split_metric: "gmv"`，命中 fanout 风险时自动切到行级指标（`SUM(oi.line_amount)`）；
3. 没有可切换指标时 **明确 skip 回退 LLM**，绝不返回静默错数；
4. 返回里带 `split_from` / `split_note`，回答注明「已改用商品行金额（GMV）」。

**附带发现（更严重）**：`selftest_metrics.py` 原先把 Apple=**14796** 写成黄金值——
等于把 fanout 的错误数字钉成了基准。已改为 9097，并新增「品牌拆分自动切 gmv」的断言。

### 2.2 选表强召回把无关事实表顶到第一

上一轮未提交的 `_boost_facts` 给「所有事实表」按名次加 50~70 分。实测：

```
退款金额最多的订单
  08_fact_refund   BM25 16.1 分（正确答案所在表）
  07_fact_shipment BM25  1.4 分 → +70 → 71.4 分
结果：主表 = 07_fact_shipment，SQL 去查发货，必错
```

「缺表」是少给信息，「改错排序」是给错答案，后者危害大得多。

**修复**（`plugins/nl2s/selector.py`）：

1. 废弃加分，改为 `_fact_targets()` **只召回、不改排序**；
2. 业务对象词 → 事实表映射：退款→refund、支付→payment、发货→shipment、评价→review、状态日志→status_log；
3. 主表判定优先级：**业务对象 > 人工术语表 > 商品属性/算数规则 > BM25 第一名**；
4. 先剪掉与主表不连通的分支，再补召回（否则 6 个名额会被评价/支付/客户表占满，金额表补不进来）。

回归：退款题主表回到 08；「各个品牌卖出去多少钱」能补进 04_fact_order；「库存小于100的商品」仍选商品表。

### 2.3 指标评测的黄金值与被测链路同错

`eval_metrics_200` 的品牌场景仍用 `SUM(o.paid_amount)` + 明细 JOIN 作为黄金 SQL，
修复后指标路径切到 gmv，出现 10 条「指标/维度不符」。
已把两个品牌场景（维度拆分 / 品牌过滤）的黄金值改为 `SUM(oi.line_amount)`，
200 题恢复 100/100。

> 教训：**口径改动要同时扫三处**——语义层、LLM 红线、评测黄金 SQL。
> 这次是「语义层改了、单测黄金值没改」，上一轮是「语义层改了、eval 黄金 SQL 没改」。

---

## 三、防过拟合：每次评测新增一批题

### 机制

`eval_complex.py` 引入批次注册表：

```python
BATCHES = [
    ("core-20261122", CASES),          # 固定 14 题，题面永不改，保证前后可比
    ("fresh-20261122", FRESH_20261122) # 每次新增，未参与调参
]
```

**规则（写进模块 docstring，后续必须遵守）**：

1. 每次跑复杂查询评测，**至少新增 3 条题**，旧题只增不删；
2. 最新批次**不参与调参**，只用来检验泛化；
3. 跑完不许因为失败改题面；只有能证明题面歧义时才改，并在报告写明理由；
4. `--batch` 可单跑某批；报告输出 `by_batch`，避免新题稀释固定集。

### 本轮新题（8 题 × 3 = 24 次）

| 用例 | 考点 | 覆盖的失效模式 |
|---|---|---|
| cx-15 | hierarchy | 分类树沿 parent_id 上卷到一级（递归 CTE） |
| cx-16 | payment | 支付渠道 ≠ 订单渠道；只算 success |
| cx-17 | duration | DATEDIFF 自然日差 vs TIMESTAMPDIFF 满 24 小时 |
| cx-18 | top | 客户维度先聚合再取第一（不是单笔最大） |
| cx-19 | distribution | 按评分分组计数，不凭空补 0 |
| cx-20 | top | 退款→明细→商品三级 JOIN，金额只用 refund_amount |
| cx-21 | ratio | 渠道客单价，分母是订单数 |
| cx-22 | anti | LEFT JOIN … IS NULL 反连接 |

**新题结果 22/24 = 91.7%**，唯一失败是 cx-15（1/3）——见下节。

---

## 四、剩余缺陷与风险

### P2-1 分类树上卷不稳定（cx-15，1/3）

三次尝试里两次生成**没有锚点的递归 CTE**：

```sql
WITH RECURSIVE cat AS (
  SELECT ... FROM 01_dim_category                    -- 没有 WHERE level=1
  UNION ALL
  SELECT ... FROM 01_dim_category c JOIN cat ON c.parent_id=cat.category_id
)
```

无限递归/自连接放大后，再 JOIN 商品得到 0 行——「看起来没数据」的静默错。

**根因**：层级知识只在 glossary 的「各分类」词条里，问句「各**一级**分类」
匹配不到该词条；prompt 里没有通用规则告诉模型「递归 CTE 必须先锚定根节点」。
**建议**：给 glossary 增加「一级分类/二级分类/上卷」同义词；或在红线加一条
「层级上卷必须从 category_level=1 锚定，禁止无锚点递归」。

### P2-2 core 的 cx-12 仍是题面歧义（2/3）

「各分类的退款金额」没有说是**叶子分类**还是**一级分类**：

- 黄金按商品直接所属分类（女装/休闲零食/面部护肤）；
- 应用有时上卷到一级（服饰鞋包/食品生鲜/美妆个护）——项目 glossary 的「各分类」
  词条本身写的就是「统计一级分类要沿 parent_id 上卷」，两边口径互相矛盾；
- 另有一次直接 SQL_FAILED。

core 题面已冻结，本轮不改；新批次用 cx-15 把「一级分类」写死，正好把这个问题
从「题面歧义」逼成「真实能力缺陷」——结果是 1/3，说明层级能力确实不够。

### P3 评测器仍只记录错误码

`SQL_FAILED` 没保存数据库返回的错误文本，cx-12 那次失败只能看到码。
下次应把 `error.message` 一并写进 attempts，便于归因。

---

## 五、评测器修正（避免假失败）

| # | 问题 | 修复 |
|---|---|---|
| 4 | 浮点按 6 位比较：客单价 2728.8571 vs 2728.86 被判错 | 业务数字统一按 **2 位小数**比较（金额到分、比率到 0.01） |
| 5 | cx-17 黄金未过滤 `is_deleted=1`，与项目红线不一致 | 黄金补 JOIN 订单表 + `o.is_deleted=0`；题面写明「自然日差」 |
| 6 | cx-17 没区分 DATEDIFF / TIMESTAMPDIFF | 题面明确「按自然日差」，避免把两种天数口径都算对 |

> 评测器的职责是「不骗人」：既不能假失败，也不能假通过。
> 这轮 87 次里，修掉的假失败共 4 次（cx-21 三次 + cx-17 一次）。

---

## 六、复现

```bash
# 固定集（前后对比，63 次）
python -m plugins.nl2s.tests.eval_complex --k 3 --batch core-20261122

# 本轮新题（24 次，未调参）
python -m plugins.nl2s.tests.eval_complex --k 3 --batch fresh-20261122

# 全量（87 次）
python -m plugins.nl2s.tests.eval_complex --k 3 --json results/complex_after_fresh13_final.json

# 全量回归 + 指标 200 题
python run_all_tests.py --db
python -m plugins.nl2s.tests.eval_metrics_200
```

---

## 七、可追溯（每次测试都有记录）

本轮起，测试不再只有终端输出：

1. `eval_complex` 每次运行都自动写 `results/runs/<run_id>-complex.json`
   （含每条 SQL、耗时、失败原因），即使没传 `--json`；
2. 同时往 `results/test_runs.jsonl` 追加一行台账：commit、是否 dirty、
   完整参数、题目/调用数、通过数、分批成绩、JSON 路径；
3. `run_all_tests.py` 同样自动落盘并记账（套件数、失败清单）；
4. 台账说明与今日全部记录见 `results/TEST-RUNS.md`。

> 目的：任何一个数字都能回溯到「哪次运行、哪个 commit、什么参数、逐条 SQL 是什么」。

## 附：本轮产物

- `results/complex_after_fresh13_final.json`：87 次全记录（含每次 SQL、耗时、失败明细）
- `results/test_report_after_fresh13_final.json`：58/58 套件回归
- 修改：`plugins/nl2s/metrics.py`（fanout 守卫）、`selector.py`（只召回不改分）、
  `plugin.py`（切口径透出）、`eval_complex.py`（批次）、`eval_metrics_200.py` / `selftest_metrics.py`（黄金值）、
  `data/semantics/excel_import.json`（split_metric）
