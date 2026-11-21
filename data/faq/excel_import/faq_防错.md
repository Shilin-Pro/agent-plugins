# FAQ · 防错规则（excel_import）

> 来源：e2s 生成的 schema prompt（excel2mysql/prompt_final.txt「数据事实」节）抽离。这一类知识是「执行不报错但答案是错的」的静默错误防线，nl2s 的 FAQ+RAG 检索按需注入。

### Q: 相对时间（最近N天/上月/今年）以什么日期为基准？
变体: 最近、最近什么、最近哪个、最近7天、最近30天、最近3天、最近N天、上月、今年、最近一个月、近一周、时间过滤怎么写
表: 04_fact_order
字段: order_time
答: 数据是历史快照（订单最新 2026-06-01）。相对时间必须基于数据最新时间往前推：WHERE order_time >= (SELECT DATE_SUB(MAX(order_time), INTERVAL N DAY) FROM 04_fact_order)。
禁用: CURRENT_DATE() / CURDATE() / NOW()——用现实时间过滤会返回 0 行。

### Q: JOIN 明细表后求和金额为什么变大了？
变体: 金额翻倍、重复计算、SUM 变大、一对多、行膨胀
表: 04_fact_order, 05_fact_order_item, 10_fact_order_status_log
字段: order_id
答: JOIN 一对多明细后对主表金额 SUM 会按明细行数重复累加（状态日志表平均 3.9 条/单）。金额只在主表聚合；必须用明细时先去重：WHERE order_id IN (SELECT DISTINCT order_id FROM 05_fact_order_item)。
禁用: SELECT SUM(o.total_amount) FROM 04_fact_order o JOIN 05_fact_order_item i ON ... 这种直接 JOIN 后 SUM 主表金额的写法。

### Q: 「成交订单」「有效订单」状态怎么过滤？
变体: 成交订单数、有效订单、已完成订单、状态过滤、订单状态怎么选
表: 04_fact_order
字段: order_status
答: 必须收敛到单一枚举值，默认终态 completed（走完全流程）。问「有多少订单」不加状态过滤，问「成交多少单」必须加状态过滤。
禁用: WHERE order_status IN ('completed','paid','shipped')——三个候选全塞进 IN 等于没筛（paid/shipped 是中间态，不是终态）。

### Q: 一级分类/二级分类的订单怎么统计？
变体: 各分类、分类分布、分类层级、一级分类销售额、二级分类
表: 01_dim_category, 03_dim_product, 05_fact_order_item
字段: category_id, parent_id, category_level
答: 商品只挂在叶子分类（category_level=2/3）。统计一级分类要沿 parent_id 上卷：WHERE p.category_id IN (SELECT category_id FROM 01_dim_category WHERE category_name='X' UNION SELECT c2.category_id FROM 01_dim_category c2 JOIN 01_dim_category c1 ON c2.parent_id=c1.category_id WHERE c1.category_name='X')；二级分类用等值匹配不递归。
禁用: 直接 WHERE c.category_level=1 JOIN 商品——商品不在一级分类上，结果恒为 0。

### Q: 「最高的X」排名怎么写才稳定？
变体: 最高的、排名第一、top、前几名、排序并列
表: 04_fact_order
答: 排名出现并列时顺序不确定，ORDER BY 聚合值后必须补主键做次级排序。「最高的 X」用 LIMIT 1，「前 N 名」用 LIMIT N。
禁用: 只按聚合值排序没有次级排序键；「最高的X」忘了 LIMIT 1 返回多行。

### Q: 统计时要不要排除已删除的数据？
变体: 已删除、软删除、有效数据、is_deleted
表: 04_fact_order, 02_dim_customer, 03_dim_product
字段: is_deleted
答: 业务统计默认加 is_deleted=0（本库各业务表都有软删列）。
禁用: 忽略软删列——已删除数据会计入统计，总数虚高。
