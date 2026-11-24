## product_event_log（301 行）
主键 event_id

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| id | BIGINT | 主键/外键 ID | 1 / 9 |
| event_id | VARCHAR(128) | 主键/外键 ID | GW-1119155155-03 / GW-1119170623-03 |
| event_type | VARCHAR(64) |  | product_produced、product_sold、product_received |
| source | VARCHAR(64) |  | selftest、probe、pos、wms、gateway-e2e、team-test |
| payload | TEXT |  | {"sku_code": "SELFTE / {"product_id": null, |
| result | VARCHAR(32) |  | error、rejected、success |
| error | VARCHAR(128) |  | (pymysql.err.Operational、product_id 必须是整数 等 12 个 |
| product_id | INT | 商品 ID |  |
| received_at | DATETIME | 时间 | 2026-11-19 01:32:38 / 2026-11-19 01:32:49 |
| process_ms | INT |  | 1、2、0、3、52、75、4、5 |
