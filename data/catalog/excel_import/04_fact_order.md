## 04_fact_order（20 行）
主键 order_id
外键 customer_id→02_dim_customer

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| order_id | INT | 订单 ID |  |
| order_no | VARCHAR(64) | 订单编号 | SO202601050001 / SO202601070002 |
| customer_id | INT | 客户 ID |  |
| order_time | DATETIME | 下单时间 | 2026-01-05 / 2026-01-07 |
| order_status | VARCHAR(32) | 状态 | completed / cancelled / closed / paid / pending_payment / refunded / shipped |
| channel | VARCHAR(32) | 渠道 | app、h5、jd、miniprogram、pc、tmall |
| total_amount | DECIMAL(18, 2) | 订单总金额（优惠前） |  |
| discount_amount | DECIMAL(18, 2) | 优惠金额 | 0.00、20.00、100.00、200.00、300.00、500.00 |
| freight_amount | DECIMAL(18, 2) | 运费 | 0.00、6.00、8.00、10.00、12.00 |
| payable_amount | DECIMAL(18, 2) | 应付金额 |  |
| paid_amount | DECIMAL(18, 2) | 已付金额 |  |
| coupon_code | VARCHAR(64) | 优惠券码 | CPN2026NEW200 / CPN2026NY300 |
| receiver_province | VARCHAR(32) | 省份 | 广东 / 北京 |
| receiver_city | VARCHAR(32) | 收货城市 | 深圳 / 广州 |
| remark | VARCHAR(32) | 备注 | 不想要了、尺码不合适,申请换货、工作日送货、情人节礼物,需礼品包装、拍错了颜色、收到有破损、等待付款 |
| is_deleted | INT | 是否删除（0/1） |  |
