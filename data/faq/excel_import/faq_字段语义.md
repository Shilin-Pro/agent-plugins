# FAQ · 字段语义（excel_import）

> 来源：e2s 生成的 schema prompt（excel2mysql/prompt_final.txt「指标口径映射」节）抽离。管「算钱选哪个字段」这类口径分叉。

### Q: 算销售额该用哪个金额字段？
变体: 营收、收入、金额字段怎么选、实付还是应付
表: 04_fact_order, 05_fact_order_item
字段: paid_amount, payable_amount, line_amount
答: 订单级用 04_fact_order.paid_amount（实付，实际收到的钱）；商品/单品级用 05_fact_order_item.line_amount（行小计）。
禁用: list_price（标价）、cost_price（成本价）——绝对不能用来算销售额。

### Q: 订单表里几个金额字段分别是什么意思？
变体: 金额字段含义、total_amount 和 paid_amount 区别、应付 实付
表: 04_fact_order
字段: total_amount, discount_amount, freight_amount, payable_amount, paid_amount
答: total_amount=优惠前总额；discount_amount=优惠金额；freight_amount=运费；payable_amount=应付（优惠后含运费）；paid_amount=实付（实际收到）。算钱前先确定口径再选字段。
禁用: 看字段名猜——本库曾因 GMV/实付混用出现过「6 月销售额 19114 vs 15284」两数都对但口径错的争议。

### Q: 订单状态枚举值分别代表什么？
变体: 订单状态含义、completed 是什么状态、状态值
表: 04_fact_order
字段: order_status
答: completed=终态（走完全流程）；paid/shipped=中间态（已付款/已发货，不是终态）；cancelled/closed/refunded=异常终态（不计营收）；pending_payment=未开始。
禁用: 笼统写「已完成」不落到具体枚举值——模型必须用取值列里的英文原值。

### Q: 「渠道」用哪个字段？
变体: 渠道、来源、平台、支付渠道
表: 04_fact_order, 06_fact_payment
字段: channel, pay_channel
答: 订单表 channel=下单渠道（app/h5/jd/miniprogram/pc/tmall）；支付表 pay_channel=支付渠道（alipay/wechat/credit_card/unionpay/balance）。问「支付/付款渠道」用 pay_channel，泛指渠道/来源优先订单表 channel。
禁用: 不分语义随便选一个——「各支付渠道金额」选了 channel 会答非所问。
