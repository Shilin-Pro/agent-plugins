## 01_dim_category（20 行）
主键 category_id

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| category_id | INT | 分类ID | 1 / 2 |
| category_name | VARCHAR(32) | 分类名称 | 手机数码 / 家用电器 |
| parent_id | INT | 父分类ID | 1 / 2 |
| category_level | INT | 分类层级 | 1 / 2 |
| is_active | INT | 是否启用（0/1） | 1 |
