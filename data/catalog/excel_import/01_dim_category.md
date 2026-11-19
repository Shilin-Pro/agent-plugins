## 01_dim_category（20 行）
主键 category_id

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| category_id | INT | 分类 ID |  |
| category_name | VARCHAR(32) | 分类名称 | 手机数码 / 家用电器 |
| parent_id | INT | 上级 ID（自关联到本表） |  |
| category_level | INT | 分类层级（1=一级，2=二级） |  |
| is_active | INT | 是否启用（0/1） |  |
