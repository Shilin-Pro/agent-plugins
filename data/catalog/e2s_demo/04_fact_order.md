## 04_fact_order（20 行）
主键 order_id
外键 customer_id→02_dim_customer

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| order_id | INT | 订单ID | 3001 / 3002 |
| order_no | VARCHAR(64) | 订单编号 | SO202601050001 / SO202601070002 |
| customer_id | INT | 客户ID | 1001 / 1002 |
| order_time | DATETIME | 下单时间 | 2026-01-05 10:12:33 / 2026-01-07 14:38:02 |
| order_status | VARCHAR(32) | 订单状态 | completed / cancelled |
| channel | VARCHAR(32) | 渠道 | app、miniprogram、h5、pc、tmall、jd |
| total_amount | DECIMAL(18,2) | 总金额 | 5699.00 / 387.90 |
| discount_amount | DECIMAL(18,2) | 优惠金额 | 0.00、200.00、300.00、100.00、500.00、20.00 |
| freight_amount | DECIMAL(18,2) | 运费金额 | 0.00、10.00、8.00、6.00、12.00 |
| payable_amount | DECIMAL(18,2) | 应付金额 | 5699.00 / 397.90 |
| paid_amount | DECIMAL(18,2) | 实付金额 | 5699.00 / 397.90 |
| coupon_code | VARCHAR(64) | 优惠券码 | CPN2026NEW200 / CPN2026NY300 |
| receiver_province | VARCHAR(32) | 收货省份 | 广东 / 北京 |
| receiver_city | VARCHAR(32) | 收货城市 | 深圳 / 广州 |
| remark | VARCHAR(32) | 备注 | 请尽快发货,家里断粮了 / 拍错了颜色 |
| is_deleted | INT | 是否删除（0/1） | 0 |
