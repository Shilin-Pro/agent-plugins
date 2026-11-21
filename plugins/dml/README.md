# dml 插件：固化写操作

> LLM 只能选模板 + 填参数，**永远不能提供或修改 SQL**。

## 为什么不用 NL2SQL 写库

参数化能防注入，但**防不了「忘了写 WHERE」**。实测：

```
带 WHERE 更新 id=2   → affected_rows = 1  ✅
忘记 WHERE 的 UPDATE → affected_rows = 3  ❌ 全表被改，不报错
```

所以写操作必须是：**SQL 固化 + 参数绑定 + WHERE 完整 + 影响行数校验**。

## 数据怎么注入表里

靠 `:param` 绑定注入，驱动层转义，SQL 字符串永不拼接用户值。

```sql
UPDATE {db}.04_fact_order
   SET order_status = :to_status,                       ← 新值（模板 const 锁定）
       remark = CONCAT(COALESCE(remark,''), :audit_note) ← 自动审计备注
 WHERE order_id = :order_id                             ← 主键定位
   AND order_status = :expect_status                     ← 乐观锁
   AND is_deleted = 0                                    ← 业务过滤
```

| 段 | 谁决定 | LLM 能否改 |
|---|---|---|
| `{db}` | 调用方传，白名单校验 | 只能填库名 |
| SET 字段名 | 模板固化 | ❌ |
| `const` 值（如 to_status）| 模板锁定 | ❌ |
| WHERE 条件 | 模板固化 | ❌ |
| 自由值（remark/delta）| LLM 填，有类型/长度/范围校验 | ✅ 只能填值 |

实测注入防护：

```
输入 '; DROP TABLE 04_fact_order; --
→ 作为 remark 参数 → 预演影响 1 行
→ 04_fact_order 行数 20，表完好
```

## WHERE 完整 = 乐观锁（这点最容易忽略）

实测两个用户同时发货：

```
两人都看到 st=paid，都点发货
  用户A: 成功 affected=1
  用户B: 拦截 AFFECTED_MISMATCH，实际 0 行，已回滚
  最终: [(1, 'shipped', 'A发货')]   ← 没被覆盖
```

原理：B 的 WHERE 写 `AND st='paid'`，但 A 已改成 shipped，匹配 0 行
→ affected=0 ≠ 期望 1 → **自动 ROLLBACK**。

若 WHERE 只写 `WHERE id=1`，B 会静默覆盖 A，**不报任何错**。

## 三层保护

| 层 | 机制 |
|---|---|
| 1 | **默认 `dry_run=true`** —— 首次只返回「会影响几行」，必须显式传 `dry_run=false` 才真写 |
| 2 | **影响行数校验** —— affected 必须等于 expect_affected，否则回滚 |
| 3 | **审计表 `_dml_audit`** —— 成功和失败都留痕 |

## 现有模板（8 个）

| 模板 | SET | WHERE（含乐观锁）|
|---|---|---|
| `order_ship` | 状态=shipped + 审计备注 | order_id + **当前必须 paid** |
| `refund_finish` | 退款状态=completed | refund_id + **当前必须 approved** |
| `order_amount_adjust` | 优惠额增减 + 重算应付 | order_id + **优惠额=预期** + **状态=paid** |
| `order_remark_append` | 备注追加（不覆盖）| order_id + 未删除 |
| `customer_level_set` | 会员等级 | customer_id + **等级=预期** |
| `product_receive` | 状态=on_sale + 库存增加 | product_id + **当前必须 producing** |
| `product_sell` | 状态 + 库存扣减 | product_id + **当前必须 on_sale** + **库内 `stock_qty >= :sell_qty`** |
| `product_restock` | 库存增加 | product_id + **当前必须 on_sale** |

### 超卖防护在库内判定

`product_sell` 的库存充足性由数据库自己判断，**不依赖调用方传库存下限**（审计 P0 #5）：

```sql
UPDATE `{db}`.`03_dim_product`
   SET status = :to_status, stock_qty = stock_qty - :sell_qty
 WHERE product_id = :product_id
   AND status = :expect_status
   AND stock_qty >= :sell_qty          -- 库内值判定：库存不足则 affected=0
```

以前 `min_stock` 是外部必填参数，传 0 就能把库存扣成负数；
现在 `sell_qty` 超过真实库存时 `affected=0`，由「影响行数校验」回滚并报 `AFFECTED_MISMATCH`
（预演时 `would_affect=0`）。

## 参数与库名安全

- **整数参数严格校验**：`order_id=3001.9`、`order_id=true` 直接 `BAD_PARAMS`，
  绝不 `int()` 静默截断成 3001 / 1（审计 P0 #4）。
- **库名白名单**：设置环境变量 `DML_ALLOWED_DBS`（分号或逗号分隔）后，
  只允许操作白名单内的业务库，连库之前就拒绝；默认空 = 不限制（兼容旧行为）。

  ```powershell
  $env:DML_ALLOWED_DBS = "excel_import;demo_aftersale"
  ```

## 后期补模板：三步

### 1. 在 `registries/tasks.json` 加一条

```json
"你的模板名": {
  "zh": "中文名",
  "summary": "一句话说明",
  "when_to_use": "用户说什么话时用",
  "sql": "UPDATE `{db}`.`表名` SET 字段 = :新值 WHERE 主键 = :id AND 状态列 = :expect_status",
  "params": {
    "id":            {"type": "integer", "required": true, "desc": "主键"},
    "新值":          {"type": "string",  "required": true, "const": "固定值", "set": true},
    "expect_status": {"type": "string",  "required": true, "where": true, "desc": "预期当前状态"}
  },
  "guard": {
    "require_where": true,
    "require_state_check": true,
    "expect_affected": [1]
  },
  "audit": {"table": "_dml_audit", "op": "你的模板名"}
}
```

参数角色：

| role | 含义 |
|---|---|
| `set: true` | 要写进表的新值 |
| `where: true` | 乐观锁条件，**必须以 `expect_` 开头** |
| 都不标 | 定位/辅助参数（如主键）|

### 2. 跑校验（必做）

```powershell
$env:PYTHONIOENCODING="utf-8"
& "E:\dify实战\excel2mysql\.venv\Scripts\python.exe" -m plugins.dml.lint
```

校验 10 类错误（实测 10/10 全拦得住）：

| # | 检查项 |
|---|---|
| 1 | 只允许 UPDATE（禁 INSERT/DELETE/DROP/ALTER/...）|
| 2 | 只允许 `{db}` 占位符 |
| 3 | 必须有 WHERE |
| 4 | `require_state_check` 时 WHERE 必须有 `:expect_*` |
| 5 | 声明了参数但 SQL 没用 → 报错 |
| 6 | SQL 用了未声明参数 → 报错 |
| 7 | 乐观锁参数出现在 SET 里 → 报错 |
| 8 | 未声明 `expect_affected` → 警告 |
| 9 | 夹带多发语句 → 报错 |
| 10 | 缺 `{db}` → 报错 |

**插件每次加载模板都会自动再跑一遍 lint**，不合格直接拒绝运行。

### 3. 先预演再真写

```powershell
# 预演（默认）
'{"db":"excel_import","task":"你的模板名","params":{"id":3001}}' | & $PY -m plugins.dml.cli run --stdin

# 确认真写
'{"db":"excel_import","task":"你的模板名","params":{"id":3001},"dry_run":false}' | & $PY -m plugins.dml.cli run --stdin
```

## 命令

```powershell
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
cd E:\dify实战\agent-plugins

& $PY -m plugins.dml.cli describe        # 看 manifest
& $PY -m plugins.dml.lint                # 校验模板
```

## 边界

- 只支持 **UPDATE**。新增记录（INSERT）不做，那是 ERP 的职责。
- 不做跨表事务。需要多表一致时，应在 ERP 侧实现。
- 模板里的表名、字段名必须与真实库一致，lint 不校验表结构存在性（避免依赖 DB 连接）。