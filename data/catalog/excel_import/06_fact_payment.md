## 06_fact_payment（19 行）
主键 payment_id
外键 order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| payment_id | INT | 支付记录 ID |  |
| order_id | INT | 订单 ID |  |
| pay_no | VARCHAR(64) | 支付单号 | PAY202601050001 / PAY202601070002 |
| pay_channel | VARCHAR(32) | 渠道 | alipay、balance、credit_card、unionpay、wechat |
| pay_amount | DECIMAL(18, 2) | 支付金额 |  |
| pay_time | DATETIME | 支付时间 | 2026-01-05 / 2026-01-07 |
| pay_status | VARCHAR(32) | 支付状态 | success / failed / pending |
| trade_no | VARCHAR(64) | 支付平台交易号 |  |
| installments | INT | 分期期数 | 1、3 |
