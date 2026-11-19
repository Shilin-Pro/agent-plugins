## 07_fact_shipment（15 行）
主键 shipment_id
外键 order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| shipment_id | INT | 物流ID | 7001 / 7002 |
| order_id | INT | 订单ID | 3001 / 3002 |
| express_company | VARCHAR(32) | 快递公司 | 顺丰、中通、圆通、京东物流、邮政 |
| tracking_no | VARCHAR(64) | 运单号 | SF1234567890123 / ZTO2026010700123 |
| ship_time | DATETIME | 发货时间 | 2026-01-06 09:20:00 / 2026-01-08 10:15:00 |
| receive_time | DATETIME | 收货时间 | 2026-01-08 11:05:00 / 2026-01-10 16:40:00 |
| ship_status | VARCHAR(32) | 物流状态 | delivered / shipped |
| warehouse | VARCHAR(32) | 仓库 | 深圳仓、武汉仓、天津仓 |
