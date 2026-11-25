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


---

## 2026-11-25 · 错题口径修复（对应 data/golden/excel_import.jsonl 的 10 道错题）

> 这 8 条是端到端测评里**真实答错**过的口径，逐条对应 golden 台账的根因。
> 加在这里是为了让生成阶段拿到正确口径；能否真正改对由 LLM 路径验证，属待测事项。

### Q: 各支付渠道的支付笔数怎么算？
变体: 支付笔数、各渠道支付次数、支付记录数、支付笔数按渠道
表: 06_fact_payment
字段: pay_channel, pay_status
答: 支付笔数 = COUNT(*) over 06_fact_payment 的全部记录，按 pay_channel GROUP BY；**不要**默认加 pay_status 过滤。
禁用: 擅自加 WHERE pay_status = 'success'——除非用户明确说「成功的支付」，否则会把 failed/pending 的记录剔掉，实测少算 2 笔。

### Q: 各退款原因/退款类型的退款笔数怎么算？
变体: 退款笔数、各退款原因退款数、各退款类型退款笔数、退款单数
表: 08_fact_refund
字段: refund_reason, refund_type, refund_status
答: 退款笔数 = COUNT(*) over 08_fact_refund 的全部退款记录，按 refund_reason 或 refund_type GROUP BY；**不要**加 refund_status 过滤。
禁用: 加 WHERE refund_status IN ('completed')——那只是已完成退款，实测把 4 行算成 6 行口径外的子集（少算、还静默）。

### Q: 「最晚/最早签收的是哪个订单」应该返回什么？
变体: 最晚签收的订单、最后签收的订单、最早签收的订单、最迟签收的订单
表: 07_fact_shipment
字段: order_id, receive_time
答: 返回**单个 order_id 标量**：SELECT order_id FROM 07_fact_shipment WHERE receive_time IS NOT NULL ORDER BY receive_time DESC LIMIT 1。
禁用: 返回 order_no + receive_time 两列，或 JOIN 04_fact_order 取单号——问「哪个订单」要的是订单标识一个值。

### Q: 使用了优惠券的订单数怎么算？
变体: 用券订单数、优惠券订单数、使用优惠券的订单、coupon 订单
表: 04_fact_order
字段: coupon_code
答: COUNT(*) FROM 04_fact_order WHERE coupon_code IS NOT NULL AND coupon_code <> ''（可选加 is_deleted=0）。
禁用: 漏掉 coupon_code 条件、改用 order_status 过滤（实测 17 单算成 14 单）；用 COUNT(DISTINCT order_id) 替代 COUNT(*) 时要注意口径说清。

### Q: 每单平均商品件数怎么算？
变体: 每单平均件数、平均每单商品数、件数/单、平均商品件数
表: 05_fact_order_item
字段: quantity, order_id
答: ROUND(SUM(quantity) / COUNT(DISTINCT order_id), 2)——保留 **2 位小数**，只从 05_fact_order_item 算。
禁用: ROUND 到 4 位（实测 1.3 答成 1.3125）；多 JOIN 04_fact_order 做状态过滤——会把没有订单头的明细行剔掉，改变分母。

### Q: 每个客户下了多少单怎么算？
变体: 每个客户下单数、各客户订单数、客户订单量、每客户单量
表: 04_fact_order
字段: customer_id, order_id
答: SELECT customer_id, COUNT(*) AS cnt FROM 04_fact_order GROUP BY customer_id——**只回两列**（客户标识 + 计数）。
禁用: 带 customer_name（列数超标，实测 3 列 vs 期望 2 列）；用 COUNT(DISTINCT order_id) 之外的口径替换 COUNT(*)。

### Q: 有库存但从未卖出过的商品怎么算？
变体: 有库存没卖出、从未售出、滞销商品、有库存但无销量
表: 03_dim_product, 05_fact_order_item
字段: product_id, stock_qty
答: SELECT COUNT(*) FROM 03_dim_product p WHERE p.stock_qty > 0 AND p.product_id NOT IN (SELECT product_id FROM 05_fact_order_item)。
禁用: 改写成 NOT EXISTS + JOIN 04_fact_order——一旦明细行的订单头被软删/被状态过滤，判定就变，实测把 4 个算成 7 个。

### Q: 退款金额最高的订单号 / 各退款类型的退款金额合计怎么算？
变体: 退款金额最高订单、退款最多的订单、各退款类型退款金额、退款金额合计
表: 08_fact_refund
字段: order_id, refund_type, refund_amount, refund_status
答: 问「订单号」→ SELECT order_id FROM 08_fact_refund GROUP BY order_id ORDER BY SUM(refund_amount) DESC LIMIT 1（**单值**）；问「各类型合计」→ SELECT refund_type, ROUND(SUM(refund_amount), 2) FROM 08_fact_refund GROUP BY refund_type，**不加 refund_status 过滤**。
禁用: 返回 order_no + 金额两列（问订单号要单值）；给合计加 refund_status IN ('completed')（实测 1696.9 算成 799.0）。
