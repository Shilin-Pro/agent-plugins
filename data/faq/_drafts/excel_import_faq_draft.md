# FAQ 草稿 · excel_import

> 由 faq_import 从 e2s 生成的 schema prompt 自动切分（18 块）。
> 人工校准：补 `变体:`（业务问法触发词）、修 `答:` 的字段名为本库真实列名，
> 然后移到 data/faq/excel_import/*.md 生效（faq.py 加载 + FAQ/RAG 检索）。

### Q: 业务术语标准公式？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: | 术语 | 正确公式 | 常见错误 | |---|---|---| | **客单价** | `SUM(订单金额) / COUNT(DISTINCT 订单号)` | ❌ `AVG(订单金额)` | | **人均消费** | `SUM(订单金额) / COUNT(DISTINCT 客户号)` | ❌ 按订单数除 | | **件单价** | `SUM(行金额) / SUM(数量)` | ❌ 用商品表标价 | | **转化率** | `下单人数 / 访问人数`，分母为 0 返回 NULL | ❌ 返回 0 或报错 | | **毛利率** | `(收入 - 成本) / 收入`，分母为 0 返回 NULL | ❌ 成本用标价 |

### Q: 为什么客单价不能用 AVG？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: 有 0 元订单时（赠品、全额退款、取消订单金额归零）：  ``` 订单：100, 200, 0, 0 AVG(金额)      = (100+200+0+0)/4 = 75     ← 结果对 AVG(paid_amount) 若 0 元单的 paid_amount 是 NULL                = (100+200)/2 = 150        ← 错，漏了 2 单  SUM/COUNT(DISTINCT) = 300/4 = 75          ← 永远对 ```  **所以客单价一律用 `SUM(...) / COUNT(DISTINCT ...)`，不用 `AVG`。**

### Q: 比率类指标的通则？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: 分母可能为 0 时，用 `NULLIF(分母, 0)` 避免除零报错：  ```sql SELECT SUM(退款单数) / NULLIF(COUNT(DISTINCT 订单号), 0) AS 退款率 ```

### Q: 指标口径映射？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: **用户用业务词提问时，按下表映射到具体字段。不要自己从字段列表里随便挑。**

### Q: 候选金额字段？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: | 表 | 字段 | 角色 | |---|---|---| | `ecom_03_dim_product` | `list_price` | 标价（原价，通常不用于统计） | | `ecom_03_dim_product` | `sale_price` | 售价（商品当前定价，不是成交价） | | `ecom_03_dim_product` | `cost_price` | 成本价（算毛利用，不是售价） | | `ecom_04_fact_order` | `total_amount` | 订单总额（优惠前、不含运费调整） | | `ecom_04_fact_order` | `discount_amount` | 优惠金额（负数） | | `ecom_04_fact_order` | `freight_amount` | 运费 | | `ecom_04_fact_order` | `pa

### Q: 成交状态候选？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: - `ecom_04_fact_order.order_status` 候选：completed、paid、shipped   - 🔴 有多个候选，**必须选一个用 `=`，不许用 `IN` 全塞进去**   - 建议用终态：`completed`（走完全流程的那个） - `ecom_10_fact_order_status_log.from_status` 候选：completed、paid、shipped   - 🔴 有多个候选，**必须选一个用 `=`，不许用 `IN` 全塞进去**   - 建议用终态：`completed`（走完全流程的那个） - `ecom_10_fact_order_status_log.to_status` 候选：completed、paid、shipped   - 🔴 有多个候选，**必须选一个用 `=`，不许用 `IN` 全塞进去**   - 建议用终态

### Q: 拿不准时怎么办？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: 如果上表没有覆盖用户问的指标，**先反问用户**，不要自己造口径：  - 「销售额」但没说是否扣退款 → 反问：要不要减退款？ - 「客单价」但没说按订单还是按人 → 反问：按订单数还是客户数？ - 「成交」但有多个候选状态 → 反问：算哪个状态？

### Q: 层级结构？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: - `ecom_01_dim_category.parent_id` → `ecom_01_dim_category.category_id`  查父级/子级需要多次自连接，不能直接 JOIN 根节点。

### Q: 外键指向非叶子层级？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: - `ecom_03_dim_product.category_id` → `ecom_01_dim_category.category_id`   - 层级字段 `category_level`：level=1(6行)、level=2(12行)、level=3(2行)   - 实际指向：level=2(15行)、level=3(5行)   - 完整上卷路径：category_level=3（2 行） ← category_level=2（12 行） ← category_level=1（6 行）  ⚠️ 该外键同时指向多个层级，按分类汇总时必须先明确「汇总到哪一级」，否则同一商品会被算进不同层级导致重复。

### Q: 金额字段分布？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: | 表 | 金额字段 | 角色 | |---|---|---| | `ecom_03_dim_product` | `list_price` | 标价（原价，通常不用于统计） | | `ecom_03_dim_product` | `sale_price` | 售价（商品当前定价，不是成交价） | | `ecom_03_dim_product` | `cost_price` | 成本价（算毛利用，不是售价） | | `ecom_04_fact_order` | `total_amount` | 订单总额（优惠前、不含运费调整） | | `ecom_04_fact_order` | `discount_amount` | 优惠金额（负数） | | `ecom_04_fact_order` | `freight_amount` | 运费 | | `ecom_04_fact_order` | `

### Q: 汇总字段与明细合计？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: - `ecom_04_fact_order.total_amount` = Σ`ecom_05_fact_order_item.line_amount` —— **一致**（0 处不一致）   - 两者一致，但仍需确认 total_amount 是否含运费/优惠

### Q: 退款/售后？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: - `ecom_08_fact_refund`（6 行），金额字段：`refund_amount`  ⚠️ 问「销售额」「营收」时，是否冲减退款**需业务方明确**，不要自行假设。

### Q: 状态枚举与成交口径？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: - `ecom_03_dim_product.status`：off_shelf / on_sale / out_of_stock - `ecom_04_fact_order.order_status`：cancelled / closed / completed / paid / pending_payment / refunded / shipped   - 终态（走完全流程）：completed   - 中间态（已付款/已发货，**不是终态**）：paid, shipped   - 异常终态（不计营收）：cancelled, closed, refunded   - 未开始态：pending_payment   - 🔴 **候选成交状态（必须选一个，不许笼统说「已完成」）**：completed、paid、shipped - `ecom_06_fact_payment.pay_sta

### Q: ⏰ 时间基准？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: 数据是历史快照，最新业务时间如下：  - `ecom_02_dim_customer.register_time`：MAX = 2026-03-15 18:26:37（距今 247 天） - `ecom_03_dim_product.created_at`：MAX = 2025-11-02 10:00:00（距今 380 天） - `ecom_04_fact_order.order_time`：MAX = 2026-06-01 10:00:00（距今 169 天） - `ecom_06_fact_payment.pay_time`：MAX = 2026-05-15 16:39:44（距今 186 天） - `ecom_07_fact_shipment.ship_time`：MAX = 2026-05-16 14:10:00（距今 185 天） - `ecom_07_fact_shipmen

### Q: 一对多关系？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: | 表.字段 | 唯一值/行数 | 平均重复 | 风险 | |---|---|---|---| | `ecom_10_fact_order_status_log.order_id` | 11/43 | 3.91 条 | 🔴 高 | | `ecom_01_dim_category.parent_id` | 7/20 | 2.86 条 | 🟡 中 | | `ecom_03_dim_product.category_id` | 12/20 | 1.67 条 | 🟡 中 | | `ecom_08_fact_refund.order_item_id` | 4/6 | 1.5 条 | 🟡 中 | | `ecom_09_fact_review.order_id` | 12/16 | 1.33 条 | 🟢 低 | | `ecom_09_fact_review.customer_id` | 12/16 | 

### Q: 排名/评分字段？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: - `ecom_09_fact_review.rating`（INT）：1 / 2 / 3 / 4 / 5  ⚠️ 出现并列时排序结果不确定，必须补一个稳定的次级排序字段（如主键）。  ---  以下是当前数据库中所有表的定义。生成 SQL 时只能使用这里列出的表名和字段名。

### Q: 表间关系？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: - `ecom_03_dim_product.category_id` → `ecom_01_dim_category.category_id` - `ecom_04_fact_order.customer_id` → `ecom_02_dim_customer.customer_id` - `ecom_09_fact_review.customer_id` → `ecom_02_dim_customer.customer_id` - `ecom_05_fact_order_item.product_id` → `ecom_03_dim_product.product_id` - `ecom_09_fact_review.product_id` → `ecom_03_dim_product.product_id` - `ecom_05_fact_order_item.order_id` →

### Q: 生成 SQL 的注意事项？
变体: TODO-补业务问法（顿号分隔，如：xx、xx怎么算）
表: TODO-涉及表名（逗号分隔）
答: 1. 只输出单条 SELECT，禁止 INSERT/UPDATE/DELETE/DROP 2. 不要用 `SELECT *`，明确列出需要的字段 3. 字符串匹配默认用 `LIKE '%关键词%'`，因为用户不一定记得完整值 4. 中文列名建议用反引号包裹：`` `列名` `` 5. 时间过滤用范围查询，不要用 YEAR()/MONTH() 函数 6. 明细查询加 LIMIT 100；问「最高/最低」加 LIMIT 1 7. 多表查询必须写 JOIN 条件，参考上面的「表间关系」
