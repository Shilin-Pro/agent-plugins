## 03_dim_product（20 行）
主键 product_id
外键 category_id→01_dim_category

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| product_id | INT | 商品ID | 2001 / 2002 |
| sku_code | VARCHAR(64) | SKU编码 | SKU-IP15-128 / SKU-M60P-256 |
| product_name | VARCHAR(32) | 商品名称 | iPhone 15 128G 蓝色 / Mate 60 Pro 256G 雅川青 |
| category_id | INT | 分类ID | 100 / 101 |
| brand | VARCHAR(32) | 品牌 | Apple / 华为 |
| list_price | DECIMAL(18,2) | 标价金额 | 5999.00 / 6499.00 |
| sale_price | DECIMAL(18,2) | 售价金额 | 5699.00 / 6299.00 |
| cost_price | DECIMAL(18,2) | 成本金额 | 4800.00 / 5200.00 |
| stock_qty | INT | 库存数量 | 320 / 150 |
| status | VARCHAR(32) | 状态 | on_sale / off_shelf |
| created_at | DATETIME | 创建时间 | 2025-09-15 10:00:00 / 2025-09-20 10:00:00 |
