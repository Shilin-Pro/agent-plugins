## 08_fact_refund（6 行）
主键 refund_id
外键 order_id→04_fact_order；order_item_id→05_fact_order_item

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| refund_id | INT | 退款记录 ID |  |
| order_id | INT | 订单 ID |  |
| order_item_id | INT | 订单明细 ID |  |
| refund_no | VARCHAR(64) | 业务编号 | REF202602250001 / REF202604060002 |
| refund_type | VARCHAR(32) | 退款类型 | exchange、refund_only、return_refund |
| refund_reason | VARCHAR(32) | 退款原因 | 不想要了、口味不喜欢、商品与描述不符、商品破损、尺码不合适、重复下单 |
| refund_amount | DECIMAL(18, 2) | 退款金额 | 0.00、89.90、219.00、397.90、500.00、799.00 |
| apply_time | DATETIME | 申请时间 | 2026-02-25 / 2026-04-06 |
| finish_time | DATETIME | 完成时间 | 2026-02-27 / 2026-04-09 |
| refund_status | VARCHAR(32) | 退款状态 | completed / rejected / applied |
