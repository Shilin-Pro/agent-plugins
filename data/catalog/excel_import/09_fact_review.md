## 09_fact_review（16 行）
主键 review_id
外键 customer_id→02_dim_customer；product_id→03_dim_product；order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| review_id | INT | 评价 ID |  |
| order_id | INT | 订单 ID |  |
| product_id | INT | 商品 ID |  |
| customer_id | INT | 客户 ID |  |
| rating | INT | 评分 |  |
| content | TEXT | 内容/评价文本 | 手机很流畅,拍照效果超出预期,物流也快 / 奶粉是正品,宝宝爱喝,就是包装有点压扁 |
| review_time | DATETIME | 评价时间 | 2026-01-12 / 2026-01-15 |
| has_image | INT | 是否有图（0/1） | 0、1 |
| sentiment | VARCHAR(32) | 情感倾向 | positive / neutral |
