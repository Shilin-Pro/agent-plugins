# 结果校验（reflect / verify）：从「共 0 行」到「分类存在但没查到」

> 起因：用户问「结果谁来判定了」。查下来发现整个链路只判「SQL 能不能跑通」，
> 不判「答的是不是这个问题」。而唯一在判的环节 `empty_repair` **会给出错误断言**。
> 结论：新增 `plugins/nl2s/verify.py`（0 LLM 的结构性判定）。
> 历史 13 条「成功但返回 0 行」的记录，**13/13 现在都能给出可行动的归因**。

## 1. 问题：一个会骗人的断言

`empty_repair` 修不动空结果时会返回：

```python
{"action": "genuine_empty",
 "note": "字面量与库中取值完全一致（12 条精确命中），空结果是数据本身没有"}
```

推理是：**「取值在库里存在」+「结果为空」=「真的没数据」**。这一步跳错了。

实测反例（2026-11-24）：

```
「家用电器有哪些」
  SQL: ... JOIN 01_dim_category c ON p.category_id=c.category_id
       WHERE c.category_name = '家用电器'
  → 0 行

查库：
  「家用电器」category_level=1、parent_id=None，是**父分类**
  直接子分类 2 个
  经父子层级能查到商品 4 个
  模型那种直接 JOIN：0 个   ← 少了一层 parent_id
```

而 `empty_repair` 判 `genuine_empty`，上层信了这个断言，告诉用户「共 0 行」。

**错的断言比不判更糟**：它明确表示「别修了，真没有」，把后续所有修复可能都关掉了。

## 2. 设计：只定性，不修复，不猜意图

| | 职责 | 用不用 LLM |
|---|---|---|
| `empty_repair` | 尝试**修**（确定性值画像 → 1 次 LLM 重写） | 最多 1 次 |
| `verify`（新增） | 修复完之后给最终结果**定性** | **0 次** |

三条原则：

1. **能验证的事实才写**。「过滤值 X 在该列存在，共 20 个取值」是事实；
   「所以你漏了层级」是猜测——后者只放在 `hint` 里，且**列多个可能**。
2. **每条 issue 都要能翻成人话**，给总结模型直接用，不是 debug 信息。
3. **宁可漏报不要误报**。误报会让用户不信系统，比不报更贵。

## 3. 四类检查

### V1 空结果归因（最重要）

0 行必须是三种情况之一，混在一起就是 `genuine_empty` 那个坑：

| code | 判据 | 含义 | 严重度 |
|---|---|---|---|
| `EMPTY_NO_FILTER` | SQL 里没有取值过滤 | 表选错 / 时间范围过窄 | block |
| `VALUE_MISSING` | 过滤值不在该列取值里 | 值写错了，可修 | block |
| `STRUCTURALLY_EMPTY` | 过滤值确实存在，但结果空 | **不是没数据**，是条件/关联的问题 | block |

实现要点：用 `empty_repair.literal_pairs` 抠出 `(列, 值)`，再用 `SELECT DISTINCT`
实查该列真实取值。`LIKE '%x%'` 的 `%` 要剥掉再比。

### V2 结果被截断
`len(rows) >= max_rows` → `TRUNCATED`（warn）。「有哪些产品」返回正好 100 行，
实际可能更多。

### V3 维度没分组
问题里出现语义层某个维度的同义词（城市/品牌/月…），但 SQL 没有 `GROUP BY`
→ `DIM_MISSING`（warn）。抓的是「按城市问却给了全局汇总」。

### V4 形状不匹配
- 问「多少/一共」却返回多行 → `SHAPE_SCALAR`
- 问「有哪些/明细」却返回 1 行聚合值 → `SHAPE_LIST`

两条豁免（都是踩出来的）：「每个城市有多少订单」也含“多少”但按维度分组，
多行才对——所以 SQL 有 `GROUP BY` 或问题里有「每/各」时不判。

## 4. 集成

```python
# plugins/nl2s/plugin.py（empty_repair 之后）
vres = verifymod.check(question, gsql, rows, cols, db=db, sem=_sem, max_rows=max_rows)
data["verify"] = vres                    # 明细（前端/调试）
data["verify_summary"] = vres["summary"] # 一句人话（给总结模型和用户）
```

```
# orchestrator/router.py
SUMMARY_STRIP_KEYS += ("verify",)        # 只剥明细，summary 要留
SUMMARY_SYSTEM  += "6. 如果数据里带 verify_summary，必须用自然语言转述给用户…"
```

**这是关键的一环**：之前 `empty_repair` 的 note 只进 `trace`，而 `empty_repair`
这个 code 又在 `SUMMARY_STRIP_KEYS` 里被剥掉——总结模型根本不知道判定发生过。
现在结论走 `verify_summary` 通道，且 prompt 里明确要求转述。

## 5. 实测

### 5.1 离线回放（历史 13 条「ok 但 0 行」，用 trace 里存的 SQL，零 LLM 成本）

```
EMPTY_NO_FILTER      4 条
STRUCTURALLY_EMPTY   8 条
VALUE_MISSING        1 条
被判为「结果不可信」：13/13
```

对比改造前：13 条全部报 `ok`，用户看到「共 0 行」。

### 5.2 端到端回答对比

**「家用电器有哪些」**

- 改造前：`共 0 行`
- 改造后：
  > 这次查询没有返回任何结果，但「家用电器」这个分类在数据里确实存在，
  > **并不是没有数据**；更可能是分类的父子层级没有展开，或者多表关联时
  > 缺少条件，导致没有匹配上。
  > 建议下一步：按分类层级展开查询，或者先确认「家用电器」是父分类还是
  > 子分类，再查它下面的具体品类。

**「母婴玩具有哪些产品」**

> 这次查询没有返回任何产品，但**不能据此认为母婴玩具没有数据**——查询本身
> 没有加任何取值过滤条件却返回 0 行，更可能是选错了表或时间范围设得太窄。

### 5.3 顺手弱化了 `genuine_empty` 的断言

`empty_repair.py` 里那句「空结果是数据本身没有」改成：

```python
"字面量与库中取值完全一致（%d 条精确命中），但结果为空；"
"原因不一定是没有数据，由 verify 复核"
```

action 名保留（有消费者和自测断言），只改措辞。
`selftest_empty_repair` 50 条仍全过。

## 6. 边界（这部分要说清楚，别高估）

**① 判得出「可疑」，判不出「具体错在哪」。**

同一个 `STRUCTURALLY_EMPTY` 背后至少有三种成因，实测都出现过：

| 例子 | 真实原因 |
|---|---|
| 家用电器有哪些 | 父分类没展开（少 `parent_id` 层） |
| 哪些订单付款时失败过… | 条件自相矛盾（同一行既 `completed` 又 `<> completed`） |
| 同上，另一条 | 业务上根本没记录（`order_status` 只有 6 种当前状态，没有失败历史） |

所以 `hint` 只列"常见方向"，不敢指死一种。第三类其实**不是错误**，
是"这个库不记录这类状态"——verify 分不出来，只能提示用户去确认字段。

**② 只覆盖结构性事实。**

没做的：
- 数值合理性（金额为负、比例越界）——误报风险高，需要按指标配置区间
- 口径对照（语义层算一遍 vs LLM 的 SQL 算一遍）——语义层已有 `expr`，
  但两边口径未必可比，要先设计
- 语义相关性（模型判"答非所问"）——+1 跳，且不可复现，最后再考虑

**③ 只在 0 行时才查库。**
`_check_empty` 第一行 `if rows: return`，正常查询不增加任何开销。

## 7. 下一步（按性价比）

| 优先级 | 做什么 | 收益 |
|---|---|---|
| P0 | 口径对照：问题命中语义层指标时，用 `expr` 算一遍和 LLM SQL 对比 | 直接对准那 10 道口径错题 |
| P1 | 数值合理性（按指标配区间，不写死） | 抓金额/比例类错误 |
| P2 | verify 结论进前端（结果旁边一个提示条） | 用户不用读长句子 |
| 不做 | LLM 语义检查 | 成本高、不可复现，规则能覆盖的先做 |

## 8. 复现

```bash
python -m plugins.nl2s.tests.test_verify            # 15 项，纯 mock，秒级
python -m plugins.nl2s.tests.selftest_empty_repair  # 50 项，确认没改坏原逻辑
```

全量回归 **68/68**。数据：`results/runs/20261124-200817-regression.json`。
