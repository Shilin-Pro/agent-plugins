## 05_fact_order_item（24 行）
主键 order_item_id
外键 product_id→03_dim_product；order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| order_item_id | INT | 订单明细ID | 5001 / 5002 |
| order_id | INT | 订单ID | 3001 / 3002 |
| product_id | INT | 商品ID | 2001 / 2019 |
| sku_code | VARCHAR(64) | SKU编码 | SKU-IP15-128 / SKU-MILK-900 |
| quantity | INT | 数量 | 1、2 |
| unit_price | DECIMAL(18,2) | 单价金额 | 5699.00 / 298.00 |
| discount_amount | DECIMAL(18,2) | 优惠金额 | 0.00 |
| line_amount | DECIMAL(18,2) | 行金额 | 5699.00 / 298.00 |
| refund_qty | INT | 退款数量 | 0、1 |
