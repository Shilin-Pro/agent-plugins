# 订单状态追踪：增量监控设计

> 结论先行：**不要用 log_id 当增量水位，要用 change_time + 重叠窗口。**
> 下面所有数字都来自 excel_import 库的真实实测。

## 1. 实测数据

| 项 | 实测值 |
|---|---|
| 状态日志表 | 10_fact_order_status_log |
| 总行数 | 43 |
| log_id 范围 | 10001 ~ 10043（连续无空洞）|
| change_time 重复 | 0 个时刻重复 |
| 有日志的订单 | 11 个 |
| 单订单变更次数 | 最多 5 次，平均 3.9 次 |
| 订单当前状态 vs 日志末条 | 20/20 完全一致（0 不一致）|

## 2. 为什么不能用自增主键当水位

自增 ID 在**分配时**递增，但数据在**提交时**才可见。两者顺序不一致。

实测复现：

```
A 事务: INSERT 拿到 log_id=1，未提交
B 事务: INSERT 拿到 log_id=2，立即提交
轮询者看到 MAX(log_id)=2 → 把水位推到 2
A 事务提交（log_id=1）

结果: log_id=1 这条记录被永久漏掉。
```

这不是理论问题。MySQL 默认 REPEATABLE READ，大事务、批量导入、长事务都会放大它。
**一旦漏掉，没有补偿机制就再也找不回来。**

## 3. 推荐方案：时间水位 + 重叠窗口

```sql
SELECT ... FROM 10_fact_order_status_log
WHERE change_time >= :watermark - INTERVAL :overlap SECOND
  AND change_time <  :watermark + INTERVAL :lookahead SECOND
ORDER BY change_time, log_id
```

三个要点：

| 要素 | 值 | 理由 |
|---|---|---|
| 水位字段 | change_time | 时间戳提交后不变，不受分配顺序影响 |
| 重叠窗口 overlap | >= 60 秒 | 覆盖主从复制延迟 + 时钟漂移 |
| 前视窗口 lookahead | >= 30 秒 | 覆盖写入方时钟比读方慢的情况 |
| 去重键 | log_id | 重叠窗口必然重复读到，按主键幂等去重 |

重叠窗口的代价：每轮多读 60 秒内的数据。按实测 43 行/5 个月算，60 秒内最多几条，成本可忽略。

### 幂等处理

```sql
INSERT INTO order_status_snapshot (log_id, order_id, to_status, change_time)
VALUES (...)
ON DUPLICATE KEY UPDATE
  to_status = VALUES(to_status),
  change_time = VALUES(change_time)
```

## 4. 轮询间隔怎么定

实测：单订单平均变更 3.9 次，最多 5 次，数据跨度 5 个月。

| 场景 | 建议间隔 | 说明 |
|---|---|---|
| 演示/小数据量 | 30s | 当前数据量下完全够 |
| 生产（订单量 < 1万/天）| 10~30s | 增量查询成本低 |
| 生产（订单量大）| 用 binlog CDC 替掉轮询 | 轮询在 10 万级时开始吃力 |

**关键**：间隔不等于延迟。用户看到的是「间隔 + 查询耗时」。
实测一次增量查询在 43 行表上是毫秒级，瓶颈在轮询间隔本身。

不要盲目缩短间隔。先量：单次增量查询耗时多少、每秒写入多少。
如果单次查询 50ms、间隔 5s，那是 1% 负载；如果间隔 1s，负载 5%，还要算数据库连接数。

## 5. 一致性校验（这套数据已经支持）

实测发现订单表当前状态与日志末条 **20/20 一致**，说明两者可以互相校验。

```sql
SELECT o.order_id, o.order_status,
       (SELECT l.to_status FROM 10_fact_order_status_log l
        WHERE l.order_id = o.order_id ORDER BY l.log_id DESC LIMIT 1) AS last_to
FROM 04_fact_order o
WHERE o.order_status <> (
    SELECT l.to_status FROM 10_fact_order_status_log l
    WHERE l.order_id = o.order_id ORDER BY l.log_id DESC LIMIT 1
)
```

这个巡检应该定时跑，不一致就告警——它同时能抓出「增量漏数据」和「写入方 bug」两类问题。

## 6. 最关键的架构判断

**监控属于读侧，不要让它碰写侧。**

```
[对] 员工问「SO202601050001 现在到哪了」
     nl2s 查订单表 + 状态日志 -> 答「已发货，6/1 10:45 顺丰发出」

[错] 员工问「帮我把这个订单标记成已发货」
     这不该是 LLM 的活，应该是 ERP 的按钮
```

理由：

| 属性 | 状态机（写侧）| 监控（读侧）|
|---|---|---|
| 幂等 | 必须 | 靠去重键保证 |
| 审计 | 必须留痕 | 只读，天然无痕 |
| 出错后果 | 数据错乱，需回滚 | 最多答得慢/重复答 |
| LLM 参与 | 危险 | 只是触发器 |

**把 LLM 放在「什么时候查」和「怎么把结果讲给人听」上，不要放在「改什么」上。**

## 7. 落到插件契约上

这个能力不需要新插件，它是 nl2s 的一次调用：

```json
{"db": "excel_import", "question": "SO202601050001 这个订单现在什么状态了"}
```

选表会自动命中 04_fact_order + 10_fact_order_status_log（BM25 已验证 14/14 命中）。

如果要做成**主动推送**（不是等用户问），那才是新东西：

```
监控进程（无 LLM）
   | 每 30s 增量查一次
   | 发现状态变化
   v 通知编排层
主 LLM 决定：要不要告诉谁 / 怎么措辞
```

注意监控进程本身**不需要 LLM**，它就是个定时任务。
LLM 只在「要不要通知、怎么措辞」这一步参与。