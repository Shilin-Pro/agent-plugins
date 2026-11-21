# 商品流转事件系统（生产 → 待售 → 已售）

> 目标：让商品数据随真实业务事件持续入库、状态自动流转，同时平台侧也能查、能手动触发。
> 落地日期：2026-11-19

## 一、整体架构

```
┌─────────────────────────────────────────────────────────────┐
│  事件源（流水线 / WMS /  POS）                                │
│  ├─ 真实源：按本文协议 POST 到 /events                        │
│  └─ 无真实源：跑 simulator.py 自动产生同类事件                │
└────────────────────────┬────────────────────────────────────┘
                         │ HTTP POST (JSON)
                         ▼
┌─────────────────────────────────────────────────────────────┐
│  receiver.py  事件接收服务（独立进程，默认 :8801）             │
│   ① 校验协议 / 事件签名                                       │
│   ② 幂等检查（event_id 唯一）                                 │
│   ③ 状态机判定（producing → on_sale → sold）                  │
│   ④ 乐观锁 UPDATE + 写 product_status_log                    │
└────────────────────────┬────────────────────────────────────┘
                         │ MySQL（复用 excel2mysql/.env 的账号）
                         ▼
            excel_import.03_dim_product
            excel_import.product_status_log
                         ▲
                         │ dml 固化模板（手动补单/改状态）
┌────────────────────────┴────────────────────────────────────┐
│  agent 平台（platform_app）                                   │
│  对话问「各状态商品数」→ nl2s 查数                             │
│  对话说「把商品 2001 转待售」→ dml 模板 → Gate 人工确认        │
└─────────────────────────────────────────────────────────────┘
```

**两条写入通道互不干扰**：
- **自动通道**：事件接收器按真实事件驱动，走状态机 + 幂等 + 乐观锁。
- **手动通道**：平台对话触发 dml 模板，走 Gate 人工确认闸门。

两条通道共用同一套乐观锁条件（`WHERE status = :expect_status`），所以即使同时发生也不会互相覆盖。

## 二、状态机

| 当前状态 | 事件 | 目标状态 | 附带动作 |
|---|---|---|---|
| （无记录） | `product_produced` | `producing` | 新建商品行，`stock_qty` = 事件数量 |
| `producing` | `product_received` | `on_sale` | 入仓，`warehouse` 记录仓位 |
| `on_sale` | `product_sold` | `sold` | 扣减 `stock_qty` |
| `sold` | `product_received` | — | ❌ 非法：已售不能转待售 |
| `sold` | `product_sold` | — | ❌ 非法：不能重复售卖 |

设计原则：**状态只能往前走，不能回退**。需要回退（退货）应另建 `refund` 业务，不在这套状态机里。

### 遗留状态说明（重要）

现有 `excel_import.03_dim_product` 的 20 行数据里，状态分布是：

| 状态 | 行数 | 处理方式 |
|---|---|---|
| `on_sale` | 18 | 参与状态机，可被售出 |
| `off_shelf`（下架） | 1 | **遗留状态，不参与状态机**，事件打到它会被拒绝 |
| `out_of_stock`（缺货） | 1 | **遗留状态，不参与状态机**，事件打到它会被拒绝 |

本系统只负责**新产生的商品**（`product_produced` 事件创建，状态从 `producing` 起），以及存量 `on_sale` 商品的售出。遗留状态和它产生的边界情况留给原业务，不强行迁移——把它们纳入状态机只会让规则变复杂且语义不清。事件接收器遇到遗留状态会返回 `invalid_transition` 并留痕。

## 三、事件协议

### 3.1 通用信封

所有事件都套在同一个信封里：

```json
{
  "event_id": "EVT-20261119-000001",
  "event_type": "product_produced",
  "event_time": "2026-11-19 15:30:00",
  "source": "line-A",
  "payload": { ... }
}
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event_id` | string | 是 | 全局唯一，**幂等键**。同一个 event_id 重复投递只生效一次 |
| `event_type` | string | 是 | 三选一：`product_produced` / `product_received` / `product_sold` |
| `event_time` | string | 是 | `YYYY-MM-DD HH:MM:SS`，事件发生时间（不是投递时间） |
| `source` | string | 否 | 事件来源标识，如产线号、仓库号、门店号 |
| `payload` | object | 是 | 业务数据，字段见下 |

### 3.2 三类事件的 payload

**① 产品下线（流水线产出）→ `product_produced`**

```json
{
  "payload": {
    "sku_code": "SKU-NEW-001",
    "product_name": "测试商品A",
    "category_id": 100,
    "brand": "DemoBrand",
    "list_price": 1299.00,
    "sale_price": 999.00,
    "cost_price": 600.00,
    "qty": 50
  }
}
```

- 按 `sku_code` 建新行，`status = producing`，`stock_qty = qty`。
- 若 `sku_code` 已存在 → 视为重复生产，返回 `duplicate`，不覆盖。

**② 转入仓库 → `product_received`**

```json
{
  "payload": {
    "product_id": 2101,
    "qty": 50,
    "warehouse": "深圳仓"
  }
}
```

- `WHERE product_id = ? AND status = 'producing'`（乐观锁）。
- 成功 → `status = on_sale`，并记录 `warehouse`。
- 当前不是 `producing` → 拒绝，返回 `invalid_transition`。

**③ 售出 → `product_sold`**

```json
{
  "payload": {
    "product_id": 2101,
    "qty": 1,
    "order_no": "SO202611190001"
  }
}
```

- `WHERE product_id = ? AND status = 'on_sale' AND stock_qty >= qty`（双重乐观锁）。
- 成功 → `stock_qty = stock_qty - qty`；库存归零时 `status = sold`。
- 库存不足 → 拒绝，返回 `insufficient_stock`。

### 3.3 响应格式

```json
{
  "ok": true,
  "event_id": "EVT-20261119-000001",
  "action": "produced",
  "product_id": 2101,
  "message": "created"
}
```

失败时 `ok=false`，`error` 取以下值之一：
`bad_request` / `duplicate_event` / `invalid_transition` / `insufficient_stock` / `not_found` / `internal_error`

## 四、目录说明

| 文件 | 作用 |
|---|---|
| `README.md` | 本文档：协议、状态机、对接说明 |
| `sql/01_schema.sql` | 建 `product_status_log` 表 + 状态枚举说明（幂等可重跑） |
| `src/receiver.py` | HTTP 事件接收服务，状态机引擎 |
| `src/simulator.py` | 模拟事件发生器（无真实源时用它跑通全链路） |
| `src/db.py` | 数据库连接与配置读取（复用 `.env`） |
| `src/test_flow.py` | 端到端自测脚本 |

## 五、快速开始

```bash
PY="E:/dify实战/excel2mysql/.venv/Scripts/python.exe"
BASE="E:/dify实战/agent-plugins/stock-flow"

# 1. 建表（幂等）
"$PY" "$BASE/src/db.py" --init

# 2. 启动接收服务（另开一个终端）
"$PY" "$BASE/src/receiver.py" --port 8801

# 3a. 有真实事件源：按第三节协议 POST 到 http://127.0.0.1:8801/events
# 3b. 无真实源：跑模拟器自动产生事件
"$PY" "$BASE/src/simulator.py" --url http://127.0.0.1:8801/events --count 20 --interval 1

# 4. 端到端自测（会建临时商品，不污染现有 20 行）
"$PY" "$BASE/src/test_flow.py"

# 5. 平台侧：新增 dml 模板后，对话问「各状态商品数」即可验证
```

## 六、对接真实事件源

需要你提供两样东西，我可以把适配器补上：

1. **接入方式**：HTTP 回调（推荐）/ MQTT / Kafka / 数据库 binlog
2. **原始报文样例**：1~2 条真实的"生产完成""入仓""销售"报文

拿到后写一个 `adapter_xxx.py`，把原始报文翻译成第三节的标准信封即可，状态机引擎无需改动。

## 六·补、平台侧新增的 dml 模板

在 `plugins/dml/registries/tasks.json` 追加了 3 个固化写模板，让平台对话也能手动改商品状态（走 Gate 人工确认）：

| task | 用途 | 乐观锁条件 |
|---|---|---|
| `product_receive` | 商品转待售 | `status = :expect_status`（producing） |
| `product_sell` | 售出扣库存 | `status = :expect_status` 且 `stock_qty >= :sell_qty`（超卖由库内值判定，2026-11-21 修复） |
| `product_restock` | 在售商品补货 | `status = :expect_status`（on_sale） |

**重要设计点：`expect_*` 参数不能用 `const`。**
新增模板时一度给 `expect_status` 写了 `const`，结果 dml 的 alias 层会把调用方传入的期望值**强制覆盖**成 const 值，导致乐观锁永远匹配当前状态、形同虚设（实测：传 `producing` 被改成 `on_sale`，仍 affected=1）。
已去掉 `expect_*` 的 const，只保留 `where: true`。现在传错期望状态会正确返回 `AFFECTED_MISMATCH`。
> 对照：原有 `order_ship` / `refund_finish` 的 `expect_status` 也带 const，属于同样的历史写法；本次只修新增模板，不动存量模板以免破坏现有回归。

## 六·补二、实测结果（2026-11-19）

| 测试 | 结果 |
|---|---|
| 引擎自测 `test_flow.py` | 11/11 PASS（生产/幂等/非法流转/入仓/库存不足/售罄/遗留状态/监控） |
| HTTP 端点 | `/health` `/stats` `/latency` `/stock` `/deadletter` 全部 200 |
| 模拟器 20 事件连续推送 | 20/20 HTTP 200，状态序列全合法 |
| dml 模板 lint | 8/8 通过（含新增 3 个） |
| 平台模板真写 | 补货 3 件，库存 43→46，affected=1 |
| 平台模板乐观锁反例 | 传错期望状态 → `AFFECTED_MISMATCH` ✅ |

**处理耗时实测**：p50=2ms，p95=66ms（应用侧计时，避开了 DB 与应用 14 小时的时钟差——DB 的 `NOW()` 是 UTC，应用是北京时间，跨时钟相减会得到 -50400s 的假延迟，已改用 `process_ms` 列）。

## 七、设计取舍

| 取舍 | 选择 | 原因 |
|---|---|---|
| 状态存哪里 | 复用 `03_dim_product.status` | 不新建商品主表，语义层继续可用 |
| 历史轨迹 | 新建 `product_status_log` | 可追溯，排障时能还原每次流转 |
| 并发控制 | `WHERE status = :expect` 乐观锁 | 与 dml 插件一致，两条写入通道语义统一 |
| 幂等 | `event_id` 唯一索引 + INSERT IGNORE | 消息重投不会写重 |
| 状态回退 | 不支持 | 退货是独立业务，混进来会让状态机失去意义 |
