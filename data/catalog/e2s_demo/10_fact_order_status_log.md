## 10_fact_order_status_log（43 行）
外键 order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| log_id | INT | 日志ID | 10001 / 10002 |
| order_id | INT | 订单ID | 3001 / 3002 |
| from_status | VARCHAR(32) | 原状态 | created / pending_payment |
| to_status | VARCHAR(32) | 新状态 | created / pending_payment |
| change_time | DATETIME | 变更时间 | 2026-01-05 10:12:33 / 2026-01-05 10:12:34 |
| operator | VARCHAR(32) | 操作人 | 买家 / 系统 |
