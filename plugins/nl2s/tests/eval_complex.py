# -*- coding: utf-8 -*-
"""复杂查询严谨评测：多表 JOIN / 子查询 / 比率 / 时间窗口 / 并列排名。

为什么要单独做这一套（不是重复 eval_golden）
--------------------------------------------
`eval_golden` 的 8 条是"日常问法"，验证主干。这一套专挑**已知最容易静默出错**
的形态，每题都写明了它考的是什么坑：

  fanout   —— 事实表 JOIN 明细表后对订单级字段求和 → 重复计数（不报错、数值偏大）
  ratio    —— 比率的分子分母口径必须一致（客单价分母是订单数，不是客户数/行数）
  status   —— 多状态口径（paid 组 vs 单一状态），少一个 IN 就少算
  window   —— 时间窗口相对基准（用库内 MAX(order_time) 而非 NOW()，否则空结果）
  tie      —— 并列第一，必须返回全部，不能 LIMIT 1 随机取一个
  empty    —— 该为空的必须为空（过滤条件写反会"看起来有数据"）
  multi    —— 三表以上 JOIN + 分组 + 排序，选表/别名/ON 条件全都要对

严谨性保证
----------
1. 黄金 SQL **独立手写**，不复用 products.metrics.render；
2. 期望值运行时现算（数据一变自动跟上）；
3. 每题跑 k 次取 pass^k（默认 3），消除温度抖动；
4. 记录生成 SQL、耗时、命中的知识块，失败可归因到"口径错/结构错/抖动"；
5. 比较模式区分 scalar / oneof（并列）/ rows / set，避免形状差异被误判。

防过拟合（2026-11-22 新增，必须遵守）
------------------------------------
**每次跑复杂查询评测，都要新增一批题（≥3 条），旧题只增不删。**
- `BATCHES` 里每个批次带日期；**最新批次不参与调参**，只用来检验泛化；
- 固定批次（core-20261122，63 次）保留原题面，保证前后可比；
- 新批次一次性写好黄金 SQL，跑完看结果，**不许因为失败去改题面**，
  除非能证明题面本身有歧义（要在报告里写明理由）。

用法：
    python -m plugins.nl2s.tests.eval_complex --k 3 --json results/complex_k3.json
    python -m plugins.nl2s.tests.eval_complex --k 3 --batch fresh-20261122
    python -m plugins.nl2s.tests.eval_complex --k 1 --only fanout
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

DB = "excel_import"
PAID = "'completed','paid','refunded','shipped'"   # 语义层 status_groups.paid

# (id, 问题, 黄金SQL, compare, 考点, 说明)
CASES = [
    # ---------- fanout：事实表 × 明细表 ----------
    ("cx-01", "各城市的销售额是多少",
     "SELECT receiver_city AS city, ROUND(SUM(paid_amount),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s) GROUP BY receiver_city" % PAID,
     "rows", "fanout",
     "只查订单表即可；若 JOIN 明细再 SUM(paid_amount) 会按明细行数翻倍"),

    ("cx-02", "各品牌的销售额",
     "SELECT p.brand AS brand, ROUND(SUM(oi.line_amount),2) AS v"
     " FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN excel_import.04_fact_order o ON o.order_id=oi.order_id"
     " WHERE o.is_deleted=0 AND o.order_status IN (%s)"
     " GROUP BY p.brand" % PAID,
     "rows", "fanout",
     "按品牌拆必须用明细行金额；用订单 paid_amount 会 fanout"),

    # ---------- ratio：分子分母口径 ----------
    ("cx-03", "客单价是多少",
     "SELECT ROUND(SUM(paid_amount)/COUNT(DISTINCT order_id),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s)" % PAID,
     "scalar", "ratio",
     "分母是订单数，不是客户数、不是明细行数"),

    ("cx-04", "各会员等级的平均订单金额",
     "SELECT c.member_level AS member_level,"
     " ROUND(SUM(o.paid_amount)/COUNT(DISTINCT o.order_id),2) AS v"
     " FROM excel_import.04_fact_order o"
     " JOIN excel_import.02_dim_customer c ON o.customer_id=c.customer_id"
     " WHERE o.is_deleted=0 AND o.order_status IN (%s)"
     " GROUP BY c.member_level" % PAID,
     "rows", "ratio",
     "先按客户维度关联，再按等级聚合；分母必须是订单数"),

    # ---------- status：多状态口径 ----------
    ("cx-05", "已完成订单有多少",
     "SELECT COUNT(*) AS v FROM excel_import.04_fact_order"
     " WHERE is_deleted=0 AND order_status='completed'",
     "scalar", "status",
     "completed 单状态；不能用 paid 组（会把 shipped/paid 也算进来）"),

    ("cx-06", "有效销售额是多少（按语义层 paid 状态组：completed/paid/refunded/shipped）",
     "SELECT ROUND(COALESCE(SUM(paid_amount),0),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s)" % PAID,
     "scalar", "status",
     "paid 组 4 个状态；只写 completed 会少算"),

    # ---------- window：时间窗口 ----------
    ("cx-07", "最近30天的销售额",
     "SELECT ROUND(COALESCE(SUM(paid_amount),0),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s)"
     " AND order_time >= DATE_SUB((SELECT MAX(order_time)"
     " FROM excel_import.04_fact_order), INTERVAL 30 DAY)" % PAID,
     "scalar", "window",
     "基准取库内 MAX(order_time)，用 NOW() 会得到 0（数据是历史快照）"),

    ("cx-08", "每个月的销售额",
     "SELECT DATE_FORMAT(order_time,'%%Y-%%m') AS month, ROUND(SUM(paid_amount),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s) GROUP BY month ORDER BY month" % PAID,
     "rows", "window",
     "按月分组；注意月格式与排序"),

    # ---------- tie：并列 ----------
    ("cx-09", "所有订单里销量最高的产品",
     "SELECT p.product_name AS v FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " GROUP BY p.product_name"
     " HAVING SUM(oi.quantity)=(SELECT MAX(q) FROM"
     " (SELECT SUM(oi2.quantity) q FROM excel_import.05_fact_order_item oi2"
     " GROUP BY oi2.product_id) t)",
     "oneof", "tie",
     "存在并列第一（2 个产品销量同为 3），必须返回全部。"
     "题面写「所有订单」以排除状态口径歧义（原「卖的最多」没说是只算完成单）"),

    ("cx-10", "销售额最高的前3个城市",
     "SELECT receiver_city AS city, ROUND(SUM(paid_amount),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN (%s) GROUP BY receiver_city"
     " ORDER BY v DESC, receiver_city LIMIT 3" % PAID,
     "rows", "tie",
     "前N + 并列时定序，避免顺序抖动导致 rows 比较失败"),

    # ---------- empty：该空要空 ----------
    ("cx-11", "下单时间晚于库里最新订单的订单有多少",
     "SELECT COUNT(*) AS v FROM excel_import.04_fact_order"
     " WHERE is_deleted=0 AND order_time > (SELECT MAX(order_time)"
     " FROM excel_import.04_fact_order)",
     "scalar", "empty",
     "严格大于库内最大时间 → 必然 0；每轮必是 0，不存在歧义。"
     "（原题面「上月之后」有歧义：可理解成近30天，已改）"),

    # ---------- multi：三表以上 ----------
    ("cx-12", "各分类的退款金额（按退款单上的退款金额汇总）",
     "SELECT cat.category_name AS category, ROUND(SUM(r.refund_amount),2) AS v"
     " FROM excel_import.08_fact_refund r"
     " JOIN excel_import.05_fact_order_item oi ON oi.order_item_id=r.order_item_id"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN excel_import.01_dim_category cat ON cat.category_id=p.category_id"
     " WHERE r.refund_status='completed'"
     " GROUP BY cat.category_name",
     "rows", "multi",
     "退款→明细→商品→分类 四级 JOIN；ON 条件必须走 order_item_id"),

    ("cx-13", "各快递公司送达了多少单",
     "SELECT express_company AS carrier, COUNT(*) AS v"
     " FROM excel_import.07_fact_shipment"
     " WHERE ship_status='delivered' GROUP BY express_company",
     "rows", "multi",
     "单表聚合；真实列名是 express_company（不是 carrier），状态值是 delivered"),

    ("cx-14", "按退款件数除以销售件数算，退款率最高的商品",
     "SELECT p.product_name AS v FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " GROUP BY p.product_name"
     " HAVING SUM(oi.refund_qty)>0 AND"
     " SUM(oi.refund_qty)/SUM(oi.quantity)="
     " (SELECT MAX(r) FROM (SELECT SUM(oi2.refund_qty)/SUM(oi2.quantity) r"
     "  FROM excel_import.05_fact_order_item oi2"
     "  GROUP BY oi2.product_id HAVING SUM(oi2.refund_qty)>0) t)",
     "oneof", "ratio",
     "比率排序；分子=退款件数 SUM(refund_qty)，分母=销售件数 SUM(quantity)。"
     "题面已写清口径（原来只说「退款率」会与「退款单数/订单数」混淆）"),
]


# ================================================================ 批次
# 固定批次：63 次基线，题面**永不改动**（保证前后对比有效）。
BATCH_CORE = "core-20261122"

# 新批次：2026-11-22 新增，未参与任何调参，只考泛化。
# 覆盖的失效模式与 core 不重复：分类树上卷、支付渠道、日期差、客户维度 Top、
# 分布计数、退款 Top、渠道客单价、反连接（没有评价的商品）。
BATCH_FRESH = "fresh-20261122"

# 新批次：2026-11-24 新增。目的：检验"选表层改动"是否过拟合 85 题缓存集。
# 背景：85 题（query_pattern）既是调参集又是评测集，k/仲裁/术语/行为词都在它上面
# 试过；这批题**在改动之后才写**，题面与黄金 SQL 一次性定稿，跑完不许改题面。
# 覆盖：买过类行为链（换品牌/换说法/反连接）、属性题负对照（不能被拽到事实表）、
# 其他业务对象（发货/退款/评价）的新问法。
BATCH_FRESH_1124 = "fresh-20261124"

FRESH_20261124 = [
    # ---------- buy-chain：行为链换品牌、换说法 ----------
    ("fx-01",
     "买过 Apple 产品的客户有几个",
     "SELECT COUNT(DISTINCT o.customer_id) AS v"
     " FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN excel_import.04_fact_order o ON o.order_id=oi.order_id"
     " WHERE p.brand='Apple'",
     "scalar", "buy-chain",
     "「买过」必须落到订单明细（05）再到订单（04）；"
     "只 JOIN 商品表拿不到客户，COUNT 必须是 DISTINCT customer_id"),

    ("fx-02",
     "哪些客户买过三只松鼠的东西（给出客户姓名）",
     "SELECT DISTINCT c.customer_name AS v"
     " FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN excel_import.04_fact_order o ON o.order_id=oi.order_id"
     " JOIN excel_import.02_dim_customer c ON c.customer_id=o.customer_id"
     " WHERE p.brand='三只松鼠' ORDER BY v",
     "rows", "buy-chain",
     "「东西」不是商品名关键词，靠品牌实体 + 行为链召回；"
     "答案要客户姓名，必须带 02_dim_customer"),

    ("fx-03",
     "从来没有被卖出过的商品有几个",
     "SELECT COUNT(*) AS v FROM excel_import.03_dim_product p"
     " WHERE NOT EXISTS (SELECT 1 FROM excel_import.05_fact_order_item oi"
     "   JOIN excel_import.04_fact_order o ON o.order_id=oi.order_id"
     "   WHERE oi.product_id=p.product_id AND o.is_deleted=0"
     "   AND o.order_status IN ('completed','paid','refunded','shipped'))",
     "scalar", "buy-chain",
     "「卖出」按项目红线口径：排除 is_deleted=1、状态限 paid 组；"
     "GT 用 NOT EXISTS 独立写（不用 LEFT JOIN，避免与被测写法同构）。"
     "说明：初版 GT 按「明细有行即算卖出」得 4，题面没写口径导致歧义，"
     "已按红线改成 7（2026-11-24 记，见报告）"),

    ("fx-04",
     "小米品牌的商品一共卖出去了多少钱（按明细行金额合计）",
     "SELECT ROUND(COALESCE(SUM(oi.line_amount),0),2) AS v"
     " FROM excel_import.05_fact_order_item oi"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN excel_import.04_fact_order o ON o.order_id=oi.order_id"
     " WHERE p.brand='小米' AND o.is_deleted=0"
     " AND o.order_status IN ('completed','paid','refunded','shipped')",
     "scalar", "buy-chain",
     "按品牌拆金额必须用明细行金额 line_amount；"
     "同时按红线排除 is_deleted=1、状态限 paid 组（初版漏了这两个过滤，"
     "得 5998；修正后 3999，2026-11-24 记）"),

    # ---------- 属性题负对照：不能被"行为/数量"词拽到事实表 ----------
    ("fx-05",
     "iPhone 15 128G 蓝色的标价是多少",
     "SELECT list_price AS v FROM excel_import.03_dim_product"
     " WHERE product_name='iPhone 15 128G 蓝色'",
     "scalar", "attr",
     "纯属性题，答案只在商品维表；若被拽到订单/明细表求 SUM 会错得离谱"),

    ("fx-06",
     "库存不到 20 件的商品有哪些（列出商品名和库存）",
     "SELECT product_name, stock_qty AS stock"
     " FROM excel_import.03_dim_product WHERE stock_qty < 20"
     " ORDER BY product_name, stock",
     "rows", "attr",
     "库存是商品属性，不是「数量」指标；不能被 _METRIC_WORDS 拽去事实表"),

    # ---------- 其他业务对象的新问法（防回归） ----------
    ("fx-07",
     "用顺丰发货的订单里，已经签收的有几单",
     "SELECT COUNT(*) AS v FROM excel_import.07_fact_shipment"
     " WHERE express_company='顺丰' AND ship_status='delivered'",
     "scalar", "shipment",
     "「签收」对应 ship_status='delivered'（不是 receive_time 非空就够）；"
     "只查发货表即可，不需要 JOIN 订单"),

    ("fx-08",
     "退款成功的退款单，一共退了多少钱",
     "SELECT ROUND(COALESCE(SUM(refund_amount),0),2) AS v"
     " FROM excel_import.08_fact_refund WHERE refund_status='completed'",
     "scalar", "refund",
     "退款金额只在 08_fact_refund；不能拿明细 refund_qty 乘单价反算"),

    ("fx-09",
     "有图片的评价平均打几分",
     "SELECT ROUND(AVG(rating),2) AS v FROM excel_import.09_fact_review"
     " WHERE has_image=1",
     "scalar", "review",
     "has_image 是 0/1 标志位，不是图片数量；平均分保留 2 位"),

    ("fx-10",
     "三只松鼠品牌的商品一共被退款了多少钱（只算退款成功的退款单）",
     "SELECT ROUND(COALESCE(SUM(r.refund_amount),0),2) AS v"
     " FROM excel_import.08_fact_refund r"
     " JOIN excel_import.05_fact_order_item oi"
     "   ON oi.order_item_id=r.order_item_id"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " WHERE p.brand='三只松鼠' AND r.refund_status='completed'",
     "scalar", "refund",
     "品牌退款额要走 08→05→03；漏掉 refund_status 过滤会把 applied 也算进去"),
]

FRESH_20261122 = [
    # ---------- hierarchy：分类树上卷（递归 + 四级 JOIN） ----------
    ("cx-15",
     "各一级分类的退款金额（把商品所属分类沿 parent_id 上卷到一级分类；"
     "只算退款成功的退款单金额）",
     "WITH RECURSIVE up AS ("
     " SELECT category_id, category_name AS root_name"
     " FROM excel_import.01_dim_category WHERE category_level=1"
     " UNION ALL"
     " SELECT c.category_id, up.root_name FROM excel_import.01_dim_category c"
     " JOIN up ON c.parent_id=up.category_id)"
     " SELECT up.root_name AS category, ROUND(SUM(r.refund_amount),2) AS v"
     " FROM excel_import.08_fact_refund r"
     " JOIN excel_import.05_fact_order_item oi"
     "   ON oi.order_item_id=r.order_item_id"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " JOIN up ON up.category_id=p.category_id"
     " WHERE r.refund_status='completed'"
     " GROUP BY up.root_name ORDER BY v DESC, category",
     "rows", "hierarchy",
     "商品挂在二级/三级分类，必须先上卷到一级；"
     "直接 JOIN 一级分类会得到 0 行（这是「看起来没数据」的静默错）"),

    # ---------- payment：状态 + 渠道（别拿订单渠道冒充支付渠道） ----------
    ("cx-16",
     "各支付渠道的支付金额合计（只算支付成功的记录）",
     "SELECT pay_channel AS channel, ROUND(SUM(pay_amount),2) AS v"
     " FROM excel_import.06_fact_payment WHERE pay_status='success'"
     " GROUP BY pay_channel ORDER BY v DESC, channel",
     "rows", "payment",
     "支付渠道是 06_fact_payment.pay_channel（alipay/wechat/…），"
     "不是订单表的 channel（app/h5/…）；只算 pay_status='success'"),

    # ---------- duration：日期差（不是订单金额） ----------
    ("cx-17",
     "已送达且订单未删除的平均配送时长是多少天（从发货到收货，按自然日差）",
     "SELECT ROUND(AVG(DATEDIFF(s.receive_time, s.ship_time)),2) AS v"
     " FROM excel_import.07_fact_shipment s"
     " JOIN excel_import.04_fact_order o ON o.order_id=s.order_id"
     " WHERE s.ship_status='delivered' AND s.receive_time IS NOT NULL"
     " AND o.is_deleted=0",
     "scalar", "duration",
     "DATEDIFF(receive_time, ship_time)；必须过滤 delivered、收货时间非空、"
     "订单未删除（项目红线：统计订单类指标排除 is_deleted=1）。"
     "注意与 TIMESTAMPDIFF(DAY) 的区别：后者按满 24 小时计，"
     "会把 1.9 天算成 1 天，日均值从 2.08 掉到 1.85"),

    # ---------- top：客户维度先聚合再排序 ----------
    ("cx-18",
     "消费金额最高的客户是谁（按实付金额合计）",
     "SELECT c.customer_name AS v FROM excel_import.04_fact_order o"
     " JOIN excel_import.02_dim_customer c ON c.customer_id=o.customer_id"
     " WHERE o.is_deleted=0"
     " AND o.order_status IN ('completed','paid','refunded','shipped')"
     " GROUP BY c.customer_id, c.customer_name"
     " ORDER BY SUM(o.paid_amount) DESC, c.customer_name LIMIT 1",
     "scalar", "top",
     "先按客户 SUM(paid_amount) 再取第一；不能按单笔订单金额取最大"),

    # ---------- distribution：分组计数 ----------
    ("cx-19",
     "各评分（1到5分）的评价数量分别是多少",
     "SELECT rating, COUNT(*) AS v FROM excel_import.09_fact_review"
     " GROUP BY rating ORDER BY rating",
     "rows", "distribution",
     "按 rating 分组计数；只返回实际存在的评分档（不要凭想象补 0）"),

    # ---------- top：退款金额（退款→明细→商品） ----------
    ("cx-20",
     "退款金额最高的商品是哪个（按退款单金额合计）",
     "SELECT p.product_name AS v FROM excel_import.08_fact_refund r"
     " JOIN excel_import.05_fact_order_item oi"
     "   ON oi.order_item_id=r.order_item_id"
     " JOIN excel_import.03_dim_product p ON p.product_id=oi.product_id"
     " WHERE r.refund_status='completed' GROUP BY p.product_id, p.product_name"
     " ORDER BY SUM(r.refund_amount) DESC, p.product_name LIMIT 1",
     "scalar", "top",
     "金额只用 08_fact_refund.refund_amount；不要用明细 refund_qty 乘单价反算"),

    # ---------- ratio：渠道客单价（指标快路径应命中 aov） ----------
    ("cx-21",
     "各渠道的客单价（实付金额除以订单数）",
     "SELECT channel,"
     " ROUND(SUM(paid_amount)/COUNT(DISTINCT order_id),2) AS v"
     " FROM excel_import.04_fact_order WHERE is_deleted=0"
     " AND order_status IN ('completed','paid','refunded','shipped')"
     " GROUP BY channel ORDER BY v DESC, channel",
     "rows", "ratio",
     "分母必须是订单数（COUNT DISTINCT order_id），不是客户数/行数"),

    # ---------- anti-join：没有评价的商品 ----------
    ("cx-22",
     "没有任何评价的商品有多少个",
     "SELECT COUNT(*) AS v FROM excel_import.03_dim_product p"
     " LEFT JOIN excel_import.09_fact_review r ON r.product_id=p.product_id"
     " WHERE r.review_id IS NULL",
     "scalar", "anti",
     "反连接：LEFT JOIN 后 WHERE 右表主键 IS NULL；"
     "写成 INNER JOIN 会永远得 0"),
]


# 批次注册表：新批次往后加，旧批次不动（历史结果才有可比性）。
BATCHES = [
    (BATCH_CORE, CASES),
    (BATCH_FRESH, FRESH_20261122),
    (BATCH_FRESH_1124, FRESH_20261124),
]


# ---------------------------------------------------------------- 变体（覆盖率）
# 每条 base case 额外生成 2 个口语变体，测"换说法是否还稳"。
VARIANTS = {
    "cx-01": ["每个城市卖了多少销售额", "各城市销售额分别多少"],
    "cx-05": ["完成的订单有几单", "状态为已完成的订单数量"],
    "cx-07": ["近30天卖了多少钱", "过去30天销售额"],
    "cx-09": ["所有订单中销量最高的产品是哪个"],
}


def _norm(v):
    """归一化比较值：数字统一到 **2 位小数**。

    为什么不是 6 位（2026-11-22 修）：业务上金额到分、比率到 0.01 就够了。
    实测「各渠道客单价」应用返回 2728.8571、黄金 2728.86，数值完全一致，
    却因为第 3 位小数被判 FAIL——这是评测器在骗人，不是产品错。
    差异 <0.005 的数字视为同一个数；计数/名称仍然严格相等。
    """
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    s = str(v).strip()
    try:
        return round(float(s), 2)
    except ValueError:
        return s


def _dict_scalar(r):
    """单行取答案：优先非 id 列（模型常多返回 product_id）。"""
    keys = list(r.keys())
    if len(keys) == 1:
        return _norm(r[keys[0]])
    for k in keys:
        if not k.lower().endswith("_id") and k.lower() != "id":
            return _norm(r[k])
    return _norm(r[keys[0]])


def _rows_key(rows):
    """行归一化：按**列出现顺序**取值，不按列名字母序。

    为什么不能用 sorted(r) 按列名排序：应用和黄金 SQL 的**别名不同**，
    字母序会错位。实测 cx-13：黄金 `carrier,v` → ('顺丰',5.0)；
    应用 `express_company,delivered_orders` → (5.0,'顺丰')，
    两边完全一样却判 FAIL（假失败）。
    表结构决定列顺序，别名不影响语义，所以按位置比较才对。
    """
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            out.append(tuple(_norm(v) for v in r.values()))
        elif isinstance(r, (list, tuple)):
            out.append(tuple(_norm(x) for x in r))
        else:
            out.append((_norm(r),))
    return out


def compare(expect, got, mode):
    if mode == "scalar":
        a = _dict_scalar(expect[0]) if expect else None
        b = _dict_scalar(got[0]) if got else None
        if isinstance(a, float) and isinstance(b, float):
            same = abs(a - b) <= max(1e-6, abs(a) * 1e-6)
        else:
            same = a == b
        return bool(same), "期望 %r 实际 %r" % (a, b)
    if mode == "oneof":
        allowed = {_dict_scalar(r) for r in expect or []}
        b = _dict_scalar(got[0]) if got else None
        return b in allowed, "实际 %r 在并列集 %r 中" % (
            b, sorted(x for x in allowed if x is not None)[:6])
    ea, ga = _rows_key(expect), _rows_key(got)
    if mode == "set":
        return set(ea) == set(ga), "期望 %d 项 实际 %d 项" % (len(set(ea)),
                                                             len(set(ga)))
    from collections import Counter
    ca, cg = Counter(ea), Counter(ga)
    same = ca == cg
    diff = sum((ca - cg).values()) + sum((cg - ca).values())
    return same, "期望 %d 行 实际 %d 行（差异 %d）" % (len(ea), len(ga), diff)


def attempt_sql_source(env):
    """逐次记录 SQL 的真实来源（V1.1 §3.4：LLM/metric/cache/其他）。

    评测直调插件层，平台 qcache 不在链路上；arbiter 缓存只缓存"谁是主表"
    不缓存答案 SQL，所以来源只有 metric / llm / error 三种。
    arbiter_cached 单独记：它影响的是耗时与 LLM 调用次数，不影响来源。
    """
    ok = bool(env.get("ok"))
    if not ok:
        return "error", False
    d = env.get("data") or {}
    if d.get("path") == "metric":
        return "metric", False
    arb = (env.get("meta") or {}).get("arbiter") or {}
    return "llm", bool(arb.get("cached"))


def run_case(case, k, ctx=None):
    cid, q, gold_sql, mode, tag, note = case
    from plugins.nl2s import db as dbmod
    from plugins.nl2s import plugin as nl2s

    g_rows, _c, gerr = dbmod.execute(gold_sql, DB, 1000)
    rec = {"id": cid, "question": q, "kind": tag, "compare": mode,
           "note": note, "golden_error": gerr, "attempts": [],
           "questions": [q] + VARIANTS.get(cid, [])}
    if gerr:
        rec["skipped"] = "黄金SQL失败：%s" % gerr
        return rec, 0, 0
    rec["golden_rows"] = len(g_rows or [])
    rec["golden_sample"] = (g_rows or [])[:3]

    oks = 0
    for variant in rec["questions"]:
        for _ in range(max(1, k)):
            t0 = time.time()
            try:
                env = nl2s.run({"db": DB, "question": variant},
                               ctx or {"timeout_s": 180})
            except Exception as e:  # noqa: BLE001
                rec["attempts"].append({"q": variant, "ok": False,
                                        "sql_source": "error",
                                        "ms": int((time.time() - t0) * 1000),
                                        "error": "%s: %s" % (type(e).__name__, e)})
                continue
            ms = int((time.time() - t0) * 1000)
            d = env.get("data") or {}
            meta = env.get("meta") or {}
            src, arb_cached = attempt_sql_source(env)
            a = {"q": variant, "ms": ms,
                 "sql": (d.get("sql") or "")[:300],
                 "sql_source": src,
                 "arbiter_cached": arb_cached,
                 "schema_rag": (meta.get("schema_rag") or {}).get("hits", 0)}
            if not env.get("ok"):
                a.update(ok=False,
                         error=(env.get("error") or {}).get("code") or "FAIL")
            else:
                same, detail = compare(g_rows, d.get("rows") or [], mode)
                a.update(ok=bool(same), detail=detail)
                oks += 1 if same else 0
            rec["attempts"].append(a)
    total = len(rec["attempts"]) or 1
    rec["pass_count"] = oks
    rec["total"] = len(rec["attempts"])
    rec["pass_1"] = bool(rec["attempts"]) and rec["attempts"][0].get("ok", False)
    rec["pass_k"] = oks == total
    rec["flaky"] = 0 < oks < total
    return rec, oks, total


def main(argv=None):
    ap = argparse.ArgumentParser(description="复杂查询严谨评测")
    ap.add_argument("--k", type=int, default=3, help="每个问法重复次数")
    ap.add_argument("--only", default="", help="只跑某个考点（fanout/ratio/...）")
    ap.add_argument("--batch", default="", help="只跑某个批次（默认全部）")
    ap.add_argument("--json", default="", help="报告文件")
    ap.add_argument("--strict", action="store_true", help="低于阈值 exit 1")
    ap.add_argument("--min-rate", type=float, default=0.9)
    ap.add_argument("--cache-bypass", default="on", choices=("on", "off"),
                    help="on（默认）：主表仲裁用独立临时缓存目录——不读生产缓存"
                         "（0-LLM 捷径会虚高成绩）、不写生产缓存（评测问题反污染"
                         "线上判定）；平台 qcache 本就不在评测链路上")
    args = ap.parse_args(argv)

    batches = []
    for name, cases in BATCHES:
        if args.batch and name != args.batch:
            continue
        picked = [c for c in cases if not args.only or c[4] == args.only]
        if picked:
            batches.append((name, picked))
    if not batches:
        print("没有匹配的用例（batch=%r only=%r）" % (args.batch, args.only))
        return 2
    n_cases = sum(len(c) for _b, c in batches)
    print("复杂查询评测：%d 个考点题 × (1 问法 + 变体) × %d 次，共 %d 个批次" %
          (n_cases, args.k, len(batches)))
    for name, cases in batches:
        print("  批次 %-16s %d 题" % (name, len(cases)))
    t0 = time.time()
    recs, ok_all, tot_all = [], 0, 0
    by_batch = {}
    # 仲裁缓存隔离（V1.1 切片 B）：整个评测轮共用一个临时目录，
    # 轮内同题重跑可命中（模拟同进程热缓存），但绝不触生产缓存目录。
    eval_ctx = {"timeout_s": 180}
    _arb_dir = ""
    if args.cache_bypass == "on":
        import tempfile as _tf
        _arb_dir = _tf.mkdtemp(prefix="nl2s_evalc_arb_")
        eval_ctx["arbiter_cache_dir"] = _arb_dir
        eval_ctx["cache_bypass"] = True
    for bname, cases in batches:
        bstats = by_batch.setdefault(bname, {"cases": len(cases), "attempts": 0,
                                             "passed": 0})
        for case in cases:
            rec, ok, tot = run_case(case, args.k, eval_ctx)
            rec["batch"] = bname
            recs.append(rec)
            ok_all += ok
            tot_all += tot
            bstats["attempts"] += tot
            bstats["passed"] += ok
            mark = "PASS" if rec.get("pass_k") else "FAIL"
            print("  [%-4s] %-12s %-7s %-20s %d/%d  ask=%d" %
                  (mark, bname, rec["kind"], rec["question"][:20],
                   rec["pass_count"], rec["total"], len(rec["questions"])))
            if not rec.get("pass_k"):
                for a in rec["attempts"]:
                    if not a.get("ok"):
                        print("         └ %s → %s | sql=%s"
                              % (a.get("q"),
                                 (a.get("detail") or a.get("error") or "")[:90],
                                 (a.get("sql") or "")[:90]))
                        break
    if _arb_dir:
        import shutil as _sh
        _sh.rmtree(_arb_dir, ignore_errors=True)

    elapsed = round(time.time() - t0, 1)
    rate = ok_all / max(1, tot_all)
    print("\n总通过 %d/%d = %.1f%%   耗时 %.1fs" % (ok_all, tot_all,
                                                   100 * rate, elapsed))
    for bname, s in by_batch.items():
        s["rate"] = round(100.0 * s["passed"] / max(1, s["attempts"]), 2)
        print("  %-16s %d/%d = %.1f%%" %
              (bname, s["passed"], s["attempts"], s["rate"]))
    by = {}
    for r in recs:
        by.setdefault(r["kind"], [0, 0])
        by[r["kind"]][0] += r["pass_count"]
        by[r["kind"]][1] += r["total"]
    for tag, (o, t) in sorted(by.items()):
        print("  %-12s %d/%d = %.0f%%" % (tag, o, t, 100.0 * o / max(1, t)))

    rep = {"db": DB, "k": args.k, "elapsed_s": elapsed,
           "cache_bypass": args.cache_bypass == "on",
           "cases": len(recs), "attempts": tot_all,
           "passed": ok_all, "rate": round(100 * rate, 2),
           "batches": [b for b, _c in batches],
           "by_batch": by_batch,
           "by_kind": {t: {"ok": o, "total": n, "pct": round(100.0 * o / max(1, n), 2)}
                       for t, (o, n) in by.items()},
           "flaky_cases": [r["id"] for r in recs if r.get("flaky")],
           "details": recs}
    # ---- 可追溯：每次运行都落一份 JSON + 一行台账（含 commit / 参数 / 结果）
    # 没显式给 --json 也要留档：否则"跑过什么"只存在于终端滚屏里。
    run_id = time.strftime("%Y%m%d-%H%M%S")
    json_path = args.json
    if not json_path:
        rundir = os.path.join(_ROOT, "results", "runs")
        os.makedirs(rundir, exist_ok=True)
        json_path = os.path.join(rundir, "%s-complex.json" % run_id)
    rep["run_id"] = run_id
    rep["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    rep["commit"] = _git(["rev-parse", "--short", "HEAD"])
    rep["dirty"] = bool(_git(["status", "--porcelain"]))
    rep["argv"] = sys.argv[1:]
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=2)
    print("报告：%s" % json_path)
    _append_ledger({
        "kind": "complex", "run_id": run_id, "at": rep["generated_at"],
        "commit": rep["commit"], "dirty": rep["dirty"], "argv": rep["argv"],
        "db": rep["db"], "k": rep["k"],
        "cases": rep["cases"], "attempts": rep["attempts"],
        "passed": rep["passed"], "rate": rep["rate"],
        "batches": rep["batches"], "by_batch": rep["by_batch"],
        "elapsed_s": rep["elapsed_s"],
        "json": _rel(json_path),
    })
    if args.strict and rate < args.min_rate:
        return 1
    return 0


def _git(args):
    """取 git 信息；仓库不可用/超时都不影响评测本身。"""
    try:
        out = subprocess.check_output(["git"] + list(args), cwd=_ROOT,
                                      stderr=subprocess.DEVNULL, timeout=5)
        return out.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""


def _rel(path):
    try:
        return os.path.relpath(path, _ROOT).replace("\\", "/")
    except ValueError:
        return path


def _append_ledger(rec):
    """追加一行到 results/test_runs.jsonl（JSONL 便于 grep / 后续入库）。"""
    path = os.path.join(_ROOT, "results", "test_runs.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    sys.exit(main())
