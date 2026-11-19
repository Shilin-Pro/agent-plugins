## 03_fact_ticket（12 行）
主键 ticket_id
外键 agent_id→01_dim_agent；channel_id→02_dim_channel

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| ticket_id | INT | 工单ID | 9001 / 9002 |
| agent_id | INT | 客服ID | 1 / 2 |
| channel_id | INT | 渠道ID | 1 / 2 |
| created_at | DATETIME | 创建时间 | 2026-03-01 09:12:00 / 2026-03-01 10:05:00 |
| closed_at | DATETIME | 关闭时间 | 2026-03-01 09:40:00 / 2026-03-01 11:20:00 |
| status | VARCHAR(32) | 工单状态 | closed / open |
| priority | VARCHAR(32) | 优先级 | high、low、medium |
| handle_minutes | INT | 处理时长(分钟) | 28、75、15、0、25、180、40、1065、30、90 |
| satisfaction | DECIMAL(18,2) | 满意度评分 | 4.50 / 4.00 |
