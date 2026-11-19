## 02_dim_customer（20 行）
主键 customer_id

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| customer_id | INT | 客户ID | 1001 / 1002 |
| customer_no | VARCHAR(64) | 客户编号 | C202600001 / C202600002 |
| customer_name | VARCHAR(32) | 客户姓名 | 张伟 / 李娜 |
| gender | VARCHAR(32) | 性别 | 男、女 |
| mobile | VARCHAR(32) | 手机号 | 13800138001 / 13800138002 |
| email | VARCHAR(128) | 邮箱 | zhangwei@example.com / lina@example.com |
| province | VARCHAR(32) | 省份 | 广东 / 北京 |
| city | VARCHAR(32) | 城市 | 深圳 / 广州 |
| register_time | DATETIME | 注册时间 | 2026-01-02 09:15:22 / 2026-01-03 11:22:41 |
| member_level | VARCHAR(32) | 会员等级 | 金卡、普通、银卡、钻石 |
| birthday | DATE | 生日 | 1990-03-12 / 1995-07-08 |
| is_deleted | INT | 是否删除（0/1） | 0 |
