# excel_import 查询须知

> 自动生成（e2s），改口径请改 data/semantics/excel_import.json 后重新导入。

## 表

- **01_dim_category**（商品分类/类目/品类） — 20 行 / 5 列
- **02_dim_customer**（客户/用户/会员） — 20 行 / 12 列
- **03_dim_product**（商品/产品/SKU） — 20 行 / 11 列
- **04_fact_order**（订单/成交） — 20 行 / 16 列
- **05_fact_order_item**（订单明细/行项目） — 24 行 / 9 列
- **06_fact_payment**（支付/付款） — 19 行 / 9 列
- **07_fact_shipment**（发货/物流/快递） — 15 行 / 8 列
- **08_fact_refund**（退款/退货） — 6 行 / 10 列
- **09_fact_review**（评价/评论/评分） — 16 行 / 9 列
- **10_fact_order_status_log**（订单状态流转日志） — 43 行 / 6 列
- **product_event_log**（商品日志） — 301 行 / 10 列
- **product_status_log**（商品/状态日志） — 255 行 / 13 列

## 口径

- **销售额（实付）**（销售额、成交额、营业额、销售金额、卖了多少钱、营收、卖了多少）：`ROUND(COALESCE(SUM(o.paid_amount), 0), 2)`；过滤 o.is_deleted = 0；o.order_status IN {status:paid}
- **商品金额（GMV）**（gmv、商品金额、原价金额、吊牌金额、商品原价）：`ROUND(COALESCE(SUM(oi.line_amount), 0), 2)`；过滤 o.is_deleted = 0；o.order_status IN {status:paid}
- **订单数**（订单数、订单量、多少订单、多少单、几单、单量、订单总数）：`COUNT(DISTINCT o.order_id)`；过滤 o.is_deleted = 0；o.order_status IN {status:paid}
- **客户数**（客户数、客户人数、多少客户、几个客户、客户总数、买家数、用户数）：`COUNT(DISTINCT o.customer_id)`；过滤 o.is_deleted = 0；o.order_status IN {status:paid}
- **客单价**（客单价、平均订单金额、单均金额）：`ROUND(SUM(o.paid_amount) / NULLIF(COUNT(DISTINCT o.order_id), 0), 2)`；过滤 o.is_deleted = 0；o.order_status IN {status:paid}
- **人均消费**（人均消费、人均金额、平均消费、人均客单）：`ROUND(SUM(o.paid_amount) / NULLIF(COUNT(DISTINCT o.customer_id), 0), 2)`；过滤 o.is_deleted = 0；o.order_status IN {status:paid}
- **销量**（销量、卖了多少件、件数、商品件数、卖出多少件）：`COALESCE(SUM(oi.quantity), 0)`；过滤 o.is_deleted = 0；o.order_status IN {status:paid}
- **退款金额**（退款金额、退款额、退款总额、退了多少钱）：`ROUND(COALESCE(SUM(r.refund_amount), 0), 2)`；过滤 r.refund_status IN {status:refund_done}

## 状态分组

- paid = completed/paid/refunded/shipped
- completed = completed
- refund_done = completed
- cancelled = cancelled/closed
- pending = pending_payment

## 红线

- 只读查询：禁止 INSERT / UPDATE / DELETE / DDL
- 必须带 LIMIT，禁止跨库
- 结果为空时不得省掉实体过滤条件（否则拿全库总数冒充）
- 指标口径在这里定义，不在 prompt 里。改口径 = 改这个文件 + 跑 selftest_metrics。
- status_groups 是口径的唯一来源：销售额含哪些状态，只在这里改一次。
- 每个指标只有一个公式。GMV 和实付销售额是两个指标，不允许写「或」。
- 求和类指标空集返回 0；比率类（客单价/人均）空集仍为 NULL，因为无意义。
- 维度 expr 一律带表别名；use 声明需要哪些 JOIN，渲染时按 join_order 顺序拼接。
- 2026-11-21：订单状态字面量 paid（已支付未发货）计入「已支付」口径组——3006 号订单实测确认，CSV 与状态日志均为证。
