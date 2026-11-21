# -*- coding: utf-8 -*-
"""生成一套「模拟真实」的电商 CSV（10 张表），用于跑通 e2s -> nl2s -> dml -> 平台 全链路。

设计原则（不是随便造数）：
1. 字段结构与 excel2mysql/电商数据表集构建e2sql/ 完全一致（10 表 / 列名 / 列序）。
2. 业务口径自洽：
   - 订单 total_amount  = SUM(明细 line_amount)
   - 订单 payable_amount = total_amount + freight_amount - discount_amount
   - 订单 paid_amount    = payable_amount（已完成/已发货/已退款），否则 0
   - 客户累计消费不写在维表里（原测试数据 total_spent 对不上的缺陷不复现）
   - 支付/发货/退款/评价 只挂在状态匹配的订单上
   - 状态日志按 created -> 付款 -> 发货 -> 完成 的真实流转生成
3. 时间基准是「数据截止日 2026-11-18」，不是运行当天 —— 语义层的「上月/最近N天」靠它算。
4. 枚举值域刻意与 data/semantics/excel_import.json 对齐，语义配置只需改 db 名即可复用。
5. 固定随机种子，结果可复现；重跑会覆盖本目录 CSV。

用法：
    python data/_drill/generate_sim_ecom.py
"""
import csv
import os
import random
import sys
from datetime import datetime, timedelta

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sim_ecom")
SEED = 20261119
CUTOFF = datetime(2026, 11, 18, 23, 59, 59)   # 数据截止日：语义层时间维度的基准
START = datetime(2025, 12, 1, 0, 0, 0)

rnd = random.Random(SEED)

# ---- 值域：与 excel_import.json 的 dimension.values 对齐 ----
CITY_PROV = [
    ("深圳", "广东"), ("广州", "广东"), ("东莞", "广东"), ("佛山", "广东"),
    ("上海", "上海"), ("北京", "北京"), ("杭州", "浙江"), ("南京", "江苏"),
    ("成都", "四川"), ("武汉", "湖北"), ("西安", "陕西"), ("厦门", "福建"),
    ("青岛", "山东"), ("沈阳", "辽宁"), ("郑州", "河南"), ("长沙", "湖南"),
    ("重庆", "重庆"), ("天津", "天津"), ("南昌", "江西"), ("合肥", "安徽"),
    ("南宁", "广西"),
]
CHANNELS = ["app", "h5", "miniprogram", "pc", "tmall", "jd"]
CHANNEL_W = [34, 18, 20, 10, 11, 7]
PAY_CHANNELS = ["alipay", "wechat", "bank_card", "jd_pay"]
PAY_W = [38, 42, 13, 7]
MEMBER = ["普通", "银卡", "金卡", "钻石"]
MEMBER_W = [42, 30, 20, 8]
STATUS_POOL = ["completed", "shipped", "refunded", "cancelled", "closed", "pending_payment"]
STATUS_W = [58, 16, 7, 8, 5, 6]
EXPRESS = ["顺丰", "中通", "圆通", "韵达", "京东物流", " EMS"]

# 一级分类 -> 二级分类（二级分类名全部取自语义配置 category.values）
CATEGORY_TREE = [
    ("手机数码", ["手机通讯", "智能手机", "手机配件", "影音娱乐"]),
    ("电脑办公", ["电脑办公"]),
    ("服饰鞋包", ["男装", "女装", "运动鞋靴", "服饰鞋包"]),
    ("食品生鲜", ["休闲零食", "粮油调味", "食品生鲜"]),
    ("家用电器", ["大家电", "厨房小电", "家用电器"]),
    ("美妆母婴", ["面部护肤", "美妆个护", "母婴玩具", "奶粉辅食"]),
]

BRANDS = [
    "Apple", "华为", "小米", "联想", "海信", "海尔", "美的", "苏泊尔",
    "优衣库", "海澜之家", "安踏", "三只松鼠", "金龙鱼", "飞鹤",
    "兰蔻", "珀莱雅", "薇诺娜", "绿联",
]
PRODUCT_NOUNS = [
    "智能手机 128G", "无线蓝牙耳机", "快充充电宝", "便携蓝牙音箱",
    "轻薄笔记本 14寸", "机械键盘 87键", "4K 显示器", "无线鼠标",
    "纯棉短袖 T恤", "修身休闲裤", "跑步鞋", "连帽卫衣",
    "每日坚果礼盒", "东北大米 5kg", "进口车厘子 2斤", "纯牛奶 250ml*12",
    "变频空调 1.5匹", "空气炸锅 5L", "扫地机器人", "电热水壶",
    "氨基酸洁面乳", "保湿精华 30ml", "防晒霜 SPF50", "婴儿纸尿裤 L码",
]

SURNAMES = list("王李张刘陈杨黄赵周吴徐孙马朱胡林何高罗梁宋郑谢韩唐冯于董萧")
GIVEN = ["伟", "芳", "娜", "敏", "静", "强", "磊", "洋", "艳", "勇", "军", "杰",
         "娟", "涛", "明", "超", "秀英", "霞", "平", "刚", "桂英", "文博", "子涵", "欣怡"]

REFUND_REASONS = ["商品与描述不符", "七天无理由退货", "物流损坏", "尺码不合适", "质量问题"]
REVIEW_POS = ["质量很好，物流也快，满意", "和描述一致，性价比高", "包装仔细，下次还会买",
              "用了一周没问题，推荐", "客服态度好，有问题及时解决"]
REVIEW_MID = ["整体还行，包装可以再改进", "符合预期，就是物流慢了点", "东西不错，价格略高"]
REVIEW_NEG = ["收到有瑕疵，申请退款了", "与描述不符，不推荐", "用两天就出问题了"]


def money(x):
    return "%.2f" % round(x + 1e-9, 2)


def ts(d):
    return d.strftime("%Y-%m-%d %H:%M:%S")


def day(d):
    return d.strftime("%Y-%m-%d")


def rand_time(lo, hi):
    """在 [lo, hi] 之间均匀取一个时间点。"""
    span = int((hi - lo).total_seconds())
    return lo + timedelta(seconds=rnd.randint(0, max(span, 1)))


def write(name, header, rows):
    path = os.path.join(OUT, name)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return len(rows)


def main():
    os.makedirs(OUT, exist_ok=True)

    # ---------- 1. 分类 ----------
    cat_rows, cat_leaf = [], []
    cid = 1
    for parent_name, leaves in CATEGORY_TREE:
        pid = cid
        cat_rows.append([pid, parent_name, "", 1, 1 if parent_name != "美妆母婴" else 1])
        cid += 1
        for leaf in leaves:
            # 留一个停用分类，验证 is_active=0 能被识别且默认过滤
            active = 0 if leaf == "服饰鞋包" else 1
            cat_rows.append([cid, leaf, pid, 2, active])
            cat_leaf.append((cid, leaf))
            cid += 1

    # ---------- 2. 客户 ----------
    cust_rows, cust_city = [], {}
    for i in range(240):
        cid_ = 1001 + i
        city, prov = rnd.choice(CITY_PROV)
        cust_city[cid_] = (prov, city)
        name = rnd.choice(SURNAMES) + rnd.choice(GIVEN)
        reg = rand_time(datetime(2024, 1, 1), datetime(2026, 10, 20))
        cust_rows.append([
            cid_, "C2026%05d" % i, name, rnd.choice(["男", "女"]),
            "138%08d" % (10000000 + i), "user%03d@example.com" % i,
            prov, city, ts(reg), rnd.choices(MEMBER, MEMBER_W)[0],
            "19%02d-%02d-%02d" % (rnd.randint(70, 98), rnd.randint(1, 12), rnd.randint(1, 28)),
            1 if i in (17, 53, 88, 201) else 0,   # 少量逻辑删除客户
        ])

    # ---------- 3. 商品 ----------
    prod_rows, prod_by_id = [], {}
    for i in range(150):
        pid_ = 2001 + i
        cat_id, cat_name = cat_leaf[i % len(cat_leaf)]
        base = rnd.choice([29, 59, 99, 129, 199, 299, 399, 599, 899, 1299, 1999, 3999, 5699])
        noun = PRODUCT_NOUNS[i % len(PRODUCT_NOUNS)]
        brand = rnd.choice(BRANDS)
        name = "%s %s" % (brand, noun)
        lst = base * rnd.choice([10, 11, 12]) / 10.0
        sale = round(base * rnd.uniform(0.82, 0.98), 2)
        prod = dict(id=pid_, sku="SKU-%04d" % pid_, name=name, cat=cat_id,
                    brand=brand, lst=lst, sale=sale, cost=round(sale * rnd.uniform(0.55, 0.78), 2))
        prod_by_id[pid_] = prod
        prod_rows.append([
            pid_, prod["sku"], name, cat_id, brand, money(lst), money(sale),
            money(prod["cost"]), rnd.randint(0, 600),
            "off_sale" if pid_ % 37 == 0 else "on_sale",
            ts(rand_time(datetime(2025, 1, 1), datetime(2026, 9, 30))),
        ])

    # ---------- 4/5. 订单 + 明细（金额自洽的核心） ----------
    order_rows, item_rows = [], []
    oid = 3001
    iid = 5001
    # 月份权重：越近越高，保证「上月」「最近N天」都有足够样本
    months, mw = [], []
    cur = datetime(2025, 12, 1)
    while cur < CUTOFF:
        months.append(cur)
        mw.append(3 + (cur.year - 2025) * 2 + cur.month // 3)
        cur = datetime(cur.year + (cur.month == 12), (cur.month % 12) + 1, 1)

    for n in range(1600):
        m = rnd.choices(months, mw)[0]
        if m.year == 2026 and m.month == 11:
            order_time = rand_time(datetime(2026, 11, 1), CUTOFF - timedelta(hours=2))
        else:
            hi = datetime(m.year + (m.month == 12), (m.month % 12) + 1, 1) - timedelta(seconds=1)
            order_time = rand_time(m, min(hi, CUTOFF))
        status = rnd.choices(STATUS_POOL, STATUS_W)[0]
        cust_id = rnd.randint(1001, 1240)
        prov, city = cust_city[cust_id]
        channel = rnd.choices(CHANNELS, CHANNEL_W)[0]
        note_deleted = 1 if n in (42, 137, 888, 1299) else 0

        # 明细：1~4 行，同单商品不重复
        picked = rnd.sample(list(prod_by_id), rnd.randint(1, 4))
        this_items, total = [], 0.0
        for p_ in picked:
            p = prod_by_id[p_]
            qty = rnd.choices([1, 1, 1, 2, 3], [45, 25, 15, 11, 4])[0]
            unit = p["sale"]
            idisc = round(unit * qty * rnd.choice([0, 0, 0, 0.05, 0.1]), 2)
            line = round(unit * qty - idisc, 2)
            this_items.append([iid, oid, p_, p["sku"], qty, money(unit), money(idisc), money(line), 0])
            total += line
            iid += 1
        freight = rnd.choice([0, 0, 0, 8, 12])
        odisc = round(total * rnd.choice([0, 0, 0, 0.02, 0.05]), 2)
        payable = round(total + freight - odisc, 2)
        paid = payable if status in ("completed", "shipped", "refunded") else 0.0
        coupon = "TOP%d" % rnd.randint(10, 99) if odisc > 0 else ""

        order_rows.append([
            oid, "SO%s%04d" % (order_time.strftime("%Y%m%d"), n + 1), cust_id, ts(order_time),
            status, channel, money(total), money(odisc), money(freight), money(payable),
            money(paid), coupon, prov, city,
            "客户备注-%d" % n if n % 23 == 0 else "", note_deleted,
        ])
        item_rows.extend(this_items)
        oid += 1

    # ---------- 6. 支付 ----------
    pay_rows, pay_by_order = [], {}
    pid_ = 6001
    for o in order_rows:
        if float(o[10]) <= 0:
            continue
        ot = datetime.strptime(o[3], "%Y-%m-%d %H:%M:%S")
        pt = ot + timedelta(minutes=rnd.randint(1, 180))
        pay_rows.append([
            pid_, o[0], "PAY%s%04d" % (pt.strftime("%Y%m%d"), pid_),
            rnd.choices(PAY_CHANNELS, PAY_W)[0], o[10], ts(pt), "success",
            pt.strftime("%Y%m%d") + "%010d" % rnd.randint(0, 10 ** 10 - 1),
            rnd.choices([1, 3, 6, 12], [70, 15, 10, 5])[0],
        ])
        pay_by_order[o[0]] = pt
        pid_ += 1

    # ---------- 7. 发货 ----------
    ship_rows = []
    sid = 7001
    for o in order_rows:
        if o[4] not in ("shipped", "completed", "refunded"):
            continue
        pt = pay_by_order.get(o[0])
        if not pt:
            continue
        st = pt + timedelta(hours=rnd.randint(4, 72))
        has_received = o[4] in ("completed", "refunded") or rnd.random() < 0.5
        rt = st + timedelta(days=rnd.randint(1, 6), hours=rnd.randint(1, 20)) if has_received else ""
        ship_rows.append([
            sid, o[0], rnd.choice(EXPRESS), "SF%013d" % rnd.randint(0, 10 ** 13 - 1),
            ts(st), ts(rt) if rt else "", "delivered" if rt else "shipped",
            rnd.choice(["深圳仓", "广州仓", "上海仓", "北京仓", "成都仓"]),
        ])
        sid += 1

    # ---------- 8. 退款 ----------
    refund_rows = []
    rid = 8001
    items_by_order = {}
    for it in item_rows:
        items_by_order.setdefault(it[1], []).append(it)
    for o in order_rows:
        if o[4] not in ("refunded", "completed") or rnd.random() > (0.45 if o[4] == "refunded" else 0.04):
            continue
        cand = [it for it in items_by_order[o[0]] if float(it[7]) > 0]
        if not cand:
            continue
        it = rnd.choice(cand)
        ot = datetime.strptime(o[3], "%Y-%m-%d %H:%M:%S")
        at = ot + timedelta(days=rnd.randint(1, 12))
        finished = rnd.random() < 0.8
        rstatus = "completed" if finished else ("approved" if rnd.random() < 0.5 else "rejected")
        ft = at + timedelta(days=rnd.randint(1, 4)) if rstatus != "approved" else ""
        refund_rows.append([
            rid, o[0], it[0], "REF%s%04d" % (at.strftime("%Y%m%d"), rid),
            "refund_only", rnd.choice(REFUND_REASONS),
            money(float(it[7]) * rnd.choice([0.3, 0.5, 1.0])), ts(at),
            ts(ft) if ft else "", rstatus,
        ])
        rid += 1

    # ---------- 9. 评价 ----------
    review_rows = []
    vid = 9001
    for o in order_rows:
        if o[4] not in ("completed", "refunded") or rnd.random() > 0.55:
            continue
        it = rnd.choice(items_by_order[o[0]])
        ot = datetime.strptime(o[3], "%Y-%m-%d %H:%M:%S")
        rt = ot + timedelta(days=rnd.randint(3, 25), hours=rnd.randint(1, 20))
        if rt > CUTOFF:
            continue
        rating = rnd.choices([1, 2, 3, 4, 5], [4, 5, 11, 28, 52])[0]
        content = rnd.choice(REVIEW_NEG if rating <= 2 else REVIEW_MID if rating == 3 else REVIEW_POS)
        review_rows.append([
            vid, o[0], it[2], o[2], rating, content, ts(rt),
            rnd.choice([0, 0, 0, 1]), "negative" if rating <= 2 else "neutral" if rating == 3 else "positive",
        ])
        vid += 1

    # ---------- 10. 状态日志 ----------
    log_rows = []
    lid = 10001
    for o in order_rows:
        ot = datetime.strptime(o[3], "%Y-%m-%d %H:%M:%S")
        seq = [("", "created", ot)]
        st = o[4]
        if st in ("completed", "shipped", "refunded"):
            pt = pay_by_order.get(o[0], ot + timedelta(minutes=10))
            seq.append(("created", "paid", pt))
        if st in ("shipped", "completed", "refunded"):
            pt = pay_by_order.get(o[0], ot + timedelta(minutes=10))
            seq.append(("paid", "shipped", pt + timedelta(hours=rnd.randint(4, 30))))
        if st in ("completed", "refunded"):
            seq.append(("shipped", "completed", ot + timedelta(days=rnd.randint(2, 8))))
        if st == "refunded":
            seq.append(("completed", "refunded", ot + timedelta(days=rnd.randint(9, 15))))
        if st == "cancelled":
            seq.append(("created", "cancelled", ot + timedelta(minutes=rnd.randint(5, 120))))
        if st == "closed":
            seq += [("created", "paid", ot + timedelta(minutes=8)),
                    ("paid", "closed", ot + timedelta(days=3))]
        if st == "pending_payment":
            seq.append(("created", "pending_payment", ot + timedelta(minutes=1)))
        for f_, t_, tm in seq:
            log_rows.append([lid, o[0], f_, t_, ts(min(tm, CUTOFF)), "系统" if t_ != "created" else "买家"])
            lid += 1

    # ---------- 落盘 ----------
    counts = {}
    counts["01_dim_category.csv"] = write("01_dim_category.csv",
        ["category_id", "category_name", "parent_id", "category_level", "is_active"], cat_rows)
    counts["02_dim_customer.csv"] = write("02_dim_customer.csv",
        ["customer_id", "customer_no", "customer_name", "gender", "mobile", "email",
         "province", "city", "register_time", "member_level", "birthday", "is_deleted"], cust_rows)
    counts["03_dim_product.csv"] = write("03_dim_product.csv",
        ["product_id", "sku_code", "product_name", "category_id", "brand", "list_price",
         "sale_price", "cost_price", "stock_qty", "status", "created_at"], prod_rows)
    counts["04_fact_order.csv"] = write("04_fact_order.csv",
        ["order_id", "order_no", "customer_id", "order_time", "order_status", "channel",
         "total_amount", "discount_amount", "freight_amount", "payable_amount", "paid_amount",
         "coupon_code", "receiver_province", "receiver_city", "remark", "is_deleted"], order_rows)
    counts["05_fact_order_item.csv"] = write("05_fact_order_item.csv",
        ["order_item_id", "order_id", "product_id", "sku_code", "quantity", "unit_price",
         "discount_amount", "line_amount", "refund_qty"], item_rows)
    counts["06_fact_payment.csv"] = write("06_fact_payment.csv",
        ["payment_id", "order_id", "pay_no", "pay_channel", "pay_amount", "pay_time",
         "pay_status", "trade_no", "installments"], pay_rows)
    counts["07_fact_shipment.csv"] = write("07_fact_shipment.csv",
        ["shipment_id", "order_id", "express_company", "tracking_no", "ship_time",
         "receive_time", "ship_status", "warehouse"], ship_rows)
    counts["08_fact_refund.csv"] = write("08_fact_refund.csv",
        ["refund_id", "order_id", "order_item_id", "refund_no", "refund_type",
         "refund_reason", "refund_amount", "apply_time", "finish_time", "refund_status"], refund_rows)
    counts["09_fact_review.csv"] = write("09_fact_review.csv",
        ["review_id", "order_id", "product_id", "customer_id", "rating", "content",
         "review_time", "has_image", "sentiment"], review_rows)
    counts["10_fact_order_status_log.csv"] = write("10_fact_order_status_log.csv",
        ["log_id", "order_id", "from_status", "to_status", "change_time", "operator"], log_rows)

    paid_total = sum(float(o[10]) for o in order_rows)
    gmv_total = sum(float(i[7]) for i in item_rows)
    print("输出目录:", OUT)
    for k, v in counts.items():
        print("  %-32s %5d 行" % (k, v))
    print("合计 %d 行" % sum(counts.values()))
    print("口径自检: 订单实付合计 = %.2f ; 明细原价合计(GMV) = %.2f ; 差 = %.2f"
          % (paid_total, gmv_total, gmv_total - paid_total))
    print("截止日: %s ; 订单时间范围: %s ~ %s" % (day(CUTOFF), order_rows[0][3], order_rows[-1][3]))


if __name__ == "__main__":
    main()
