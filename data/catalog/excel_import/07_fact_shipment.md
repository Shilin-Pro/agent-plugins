## 07_fact_shipment（15 行）
主键 shipment_id
外键 order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| shipment_id | INT | 发货记录 ID |  |
| order_id | INT | 订单 ID |  |
| express_company | VARCHAR(32) | 快递公司 | 中通、京东物流、圆通、邮政、顺丰 |
| tracking_no | VARCHAR(64) | 物流单号 | SF1234567890123 / ZTO2026010700123 |
| ship_time | DATETIME | 发货时间 | 2026-01-06 / 2026-01-08 |
| receive_time | DATETIME | 收货时间 | 2026-01-08 / 2026-01-10 |
| ship_status | VARCHAR(32) | 发货状态 | delivered / shipped |
| warehouse | VARCHAR(32) | 仓库 | 天津仓、武汉仓、深圳仓 |
