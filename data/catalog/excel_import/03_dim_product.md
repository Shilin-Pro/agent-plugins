## 03_dim_product（20 行）
主键 product_id
外键 category_id→01_dim_category

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| product_id | INT | 商品 ID |  |
| sku_code | VARCHAR(64) | 编码 | SKU-IP15-128 / SKU-M60P-256 |
| product_name | VARCHAR(32) | 商品名称 | iPhone 15 128G 蓝色 / Mate 60 Pro 256G 雅川青 |
| category_id | INT | 分类 ID |  |
| brand | VARCHAR(32) | 品牌 | Apple / 华为 |
| list_price | DECIMAL(18, 2) | 标价（原价） |  |
| sale_price | DECIMAL(18, 2) | 售价（实际成交价） |  |
| cost_price | DECIMAL(18, 2) | 成本价 |  |
| stock_qty | INT | 库存数量 |  |
| status | VARCHAR(32) | 状态 | on_sale / off_shelf / out_of_stock |
| created_at | DATETIME | 创建时间 | 2025-09-15 / 2025-09-20 |
