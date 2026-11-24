## product_status_log（255 行）
外键 event_id→product_event_log

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| log_id | BIGINT | 日志 ID | 1 / 2 |
| product_id | INT | 商品 ID | 3001 / 3002 |
| sku_code | VARCHAR(64) | 编码 | SELFTEST-1119153329 / SELFTEST-1119153444 |
| from_status | VARCHAR(32) | 原状态 | producing / on_sale |
| to_status | VARCHAR(32) | 新状态 | producing / on_sale / sold |
| qty_delta | INT |  | 5 / -5 |
| event_id | VARCHAR(128) | 主键/外键 ID | FLOW-1119153534-0000 / FLOW-1119153534-0000 |
| event_type | VARCHAR(64) |  | product_produced、product_received、product_sold |
| source | VARCHAR(64) |  | selftest、line-2、wms、line-3、line-1、pos、gateway-e2e、team-test |
| order_no | VARCHAR(64) | 订单编号 | SO-TEST-0001 / SO-1119153534-0007 |
| warehouse | VARCHAR(64) | 仓库 | 深圳仓、北京仓、团队仓 |
| changed_at | DATETIME | 时间 | 2026-11-19 15:33:29 / 2026-11-19 15:34:44 |
| created_at | DATETIME | 创建时间 | 2026-11-19 01:33:29 / 2026-11-19 01:34:44 |
