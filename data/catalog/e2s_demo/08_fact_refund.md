## 08_fact_refund（6 行）
主键 refund_id
外键 order_id→04_fact_order；order_item_id→05_fact_order_item

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| refund_id | INT | 退款ID | 8001 / 8002 |
| order_id | INT | 订单ID | 3009 / 3015 |
| order_item_id | INT | 订单明细ID | 5010 / 5018 |
| refund_no | VARCHAR(64) | 退款编号 | REF202602250001 / REF202604060002 |
| refund_type | VARCHAR(32) | 退款类型 | refund_only、return_refund、exchange |
| refund_reason | VARCHAR(32) | 退款原因 | 商品与描述不符、商品破损、尺码不合适、不想要了、口味不喜欢、重复下单 |
| refund_amount | DECIMAL(18,2) | 退款金额 | 799.00、219.00、0.00、500.00、89.90、397.90 |
| apply_time | DATETIME | 申请时间 | 2026-02-25 10:20:00 / 2026-04-06 09:12:00 |
| finish_time | DATETIME | 完成时间 | 2026-02-27 15:30:00 / 2026-04-09 11:00:00 |
| refund_status | VARCHAR(32) | 退款状态 | completed / rejected |
