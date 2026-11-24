## 10_fact_order_status_log（43 行）
主键 log_id
外键 order_id→04_fact_order

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| log_id | INT | 日志 ID |  |
| order_id | INT | 订单 ID |  |
| from_status | VARCHAR(32) | 原状态 | created / pending_payment / completed / paid / shipped |
| to_status | VARCHAR(32) | 新状态 | created / pending_payment / cancelled / closed / completed / paid / refunded / shipped |
| change_time | DATETIME | 状态变更时间 | 2026-01-05 / 2026-01-05 |
| operator | VARCHAR(32) | 操作人 | 买家 / 系统 |
