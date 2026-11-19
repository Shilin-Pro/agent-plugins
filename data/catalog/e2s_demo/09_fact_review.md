## 09_fact_review（16 行）
主键 review_id
外键 customer_id→02_dim_customer；product_id→03_dim_product；order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| review_id | INT | 评价ID | 9001 / 9002 |
| order_id | INT | 订单ID | 3001 / 3002 |
| product_id | INT | 商品ID | 2001 / 2019 |
| customer_id | INT | 客户ID | 1001 / 1002 |
| rating | INT | 评分 | 5 / 4 |
| content | VARCHAR(32) | 内容 | 手机很流畅,拍照效果超出预期,物流也快 / 奶粉是正品,宝宝爱喝,就是包装有点压扁 |
| review_time | DATETIME | 评价时间 | 2026-01-12 20:15:00 / 2026-01-15 09:30:00 |
| has_image | INT | 是否有图（0/1） | 1、0 |
| sentiment | VARCHAR(32) | 情感倾向 | positive / neutral |
