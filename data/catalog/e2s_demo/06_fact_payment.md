## 06_fact_payment（19 行）
主键 payment_id
外键 order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| payment_id | INT | 支付ID | 6001 / 6002 |
| order_id | INT | 订单ID | 3001 / 3002 |
| pay_no | VARCHAR(64) | 支付编号 | PAY202601050001 / PAY202601070002 |
| pay_channel | VARCHAR(32) | 支付渠道 | alipay、wechat、unionpay、credit_card、balance |
| pay_amount | DECIMAL(18,2) | 支付金额 | 5699.00 / 397.90 |
| pay_time | DATETIME | 支付时间 | 2026-01-05 10:15:02 / 2026-01-07 14:39:11 |
| pay_status | VARCHAR(32) | 支付状态 | success / failed |
| trade_no | VARCHAR(64) | 交易号 | 20260105220012345678 / 42000012342026010712 |
| installments | INT | 分期数 | 1、3 |
