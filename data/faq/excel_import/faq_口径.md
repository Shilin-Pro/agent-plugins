# FAQ · 业务口径（excel_import）

> 来源：e2s 生成的 schema prompt（excel2mysql/prompt_final.txt）抽离，口径与 data/catalog/excel_import/_glossary.json 对齐。
> 供 nl2s 的 FAQ+RAG 复合检索按需注入 SQL 生成 prompt。条目格式：`### Q:` 开头，条目内 `变体:` `表:` `字段:` `答:` `禁用:` 结构化行。

### Q: 客单价怎么算？
变体: 客单价、平均订单金额、单均金额、每单平均消费
表: 04_fact_order
字段: paid_amount, order_id
答: 客单价 = SUM(paid_amount) / COUNT(DISTINCT order_id)，分母是订单数，不是客户数。
禁用: AVG(paid_amount)——有 0 元单或 NULL 时结果错；分母用 customer_id（那是人均消费 ARPU）。

### Q: 人均消费怎么算？
变体: 平均消费、人均金额、人均客单、ARPU
表: 04_fact_order, 02_dim_customer
字段: paid_amount, customer_id
答: 人均消费 = SUM(paid_amount) / COUNT(DISTINCT customer_id)，分母是客户数。
禁用: 与客单价混用——客单价分母是订单数，人均消费分母是客户数，两者是不同指标。

### Q: 销售额怎么算？
变体: 销售额、成交额、营业额、实付金额、实付、营收、卖了多少钱
表: 04_fact_order, 05_fact_order_item
字段: paid_amount, line_amount
答: 订单级销售额 = SUM(paid_amount)（实付口径），条件 is_deleted=0 且 order_status IN ('completed','shipped','refunded')（本库已配置的 paid 组口径）。
禁用: 用 SUM(line_amount) 冒充销售额（那是 GMV 商品行金额，两者本库实测差 1170 元以上）；按商品/单品汇总才用 SUM(05_fact_order_item.line_amount)，回答时要注明「商品行金额（GMV 口径）」。

### Q: GMV 是什么口径？
变体: GMV、gmv、商品金额、原价金额、商品行金额、成交总额
表: 05_fact_order_item
字段: line_amount
答: GMV = SUM(line_amount)，明细行小计（优惠前口径）。
禁用: 与销售额混用——GMV 和销售额是两个指标，问「销售额」时不许用 GMV 冒充。

### Q: 退款率怎么算？
变体: 退货率、退款比例
表: 08_fact_refund, 04_fact_order
字段: order_id
答: 退款率 = 退款单数（COUNT(DISTINCT order_id) over 08_fact_refund）/ 总订单数，分分子分母都用订单维度。
禁用: 分母用订单明细行数；分子分母维度不一致。

### Q: 复购率怎么算？
变体: 回购率、重复购买
表: 04_fact_order, 02_dim_customer
字段: customer_id
答: 复购率 = 下单 ≥2 次的客户数 / 总客户数，客户维度 COUNT(DISTINCT customer_id)。
禁用: 用订单数 / 客户数冒充复购率。

### Q: 转化率怎么算？
变体: 下单率、下单转化
表: 04_fact_order, 02_dim_customer
字段: customer_id
答: 转化率 = 下单客户数 / 总客户数（COUNT(DISTINCT customer_id)），分母为 0 返回 NULL。
禁用: 分母用订单数；除零报错（用 NULLIF 包住分母）。

### Q: 件单价怎么算？
变体: 单品均价、平均件价
表: 05_fact_order_item
字段: line_amount, quantity
答: 件单价 = SUM(line_amount) / SUM(quantity)，分子分母都来自明细表。
禁用: 用商品表标价 list_price / sale_price——那是定价不是成交价。
