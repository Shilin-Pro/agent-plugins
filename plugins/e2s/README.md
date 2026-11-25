# e2s —— Excel/CSV → MySQL 表 → 写 catalog

按 [插件契约](../../contract/plugin_protocol.md) v1 实现。职责边界（契约第 6 节）：

| | e2s |
|---|---|
| 读 Excel/CSV、清洗、推断类型 | 有 |
| 建表 / 灌数 | 有 |
| 生成 catalog 元数据 | 有 |
| 自然语言 → SQL / 执行 SELECT | **没有**（那是 nl2s 的事） |

代码里没有任何一句 SELECT 是当查询接口用的：只有 `COUNT(*)` 和 `SELECT DISTINCT ... LIMIT n`，
两者都是为了让 catalog 写得准，不对外暴露查询能力。

## 1. 单独跑

cwd 必须是 `E:\dify实战\agent-plugins`（这样 `python -m plugins.e2s.cli` 才能找到包）。
Python 必须用 excel2mysql 的 venv（系统 Python 会因 pandas/numpy 冲突崩溃）：

```powershell
$env:PYTHONIOENCODING="utf-8"
$py = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
cd "E:\dify实战\agent-plugins"

# a) 打印 manifest（stdout 一行合法 JSON）
& $py -m plugins.e2s.cli describe

# b) 导入单个文件
& $py -m plugins.e2s.cli run --params-file p.json

# c) 导入整个目录（批量）
'{"path":"E:/dify实战/excel2mysql/电商数据表集构建e2sql","db":"e2s_demo"}' | & $py -m plugins.e2s.cli run --stdin

# d) 只看结构，不写库
'{"path":"E:/data/x.xlsx","db":"demo","mode":"inspect"}' | & $py -m plugins.e2s.cli run --stdin
```

> **PowerShell 注意**：`--params '{"path":"x.csv"}'` 在 PowerShell 里双引号会被吃掉，
> 会报 `JSON 解析失败`。请用 `--stdin` 或 `--params-file`。
> 在 cmd/bash 下 `--params` 可以直接用。

### 参数

| 参数 | 必填 | 说明 |
|---|---|---|
| `path` | 是 | 文件、目录或通配符；多个用 `;` 分隔。目录会递归找 `.xlsx/.xlsm/.xls/.csv/.txt` |
| `db` | 是 | 目标库名，不存在会自动建（字符集 utf8mb4） |
| `table` | 否 | 单文件时指定表名；批量时作为前缀（`table` → `table_1`、`table_2`…） |
| `mode` | 否 | `inspect` 只探测结构不写库 / `import` 建表灌数（默认；不调 LLM） |

### ctx（orchestrator 传，CLI 下走默认值）

```python
ctx = {
  "data_dir":    "E:/dify实战/agent-plugins/data",
  "catalog_dir": "E:/dify实战/agent-plugins/data/catalog",   # 缺省就是这个
  "trace":       lambda msg: ...,     # 可选，一行日志
  "dry_run":     False,               # True 时等价 mode=inspect：完全不写库（2026-11-21 修复）
}
```

### 退出码（契约第 5 节）

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 2 | 参数错误（`BAD_PARAMS`：缺必填、JSON 格式错、库名非法、mode 值非法） |
| 3 | 运行错误（`FILE_NOT_FOUND` / `UNSUPPORTED_FORMAT` / `PARSE_FAILED` / `DB_UNAVAILABLE` …） |

### 返回信封（契约第 4 节）

成功：

```json
{"ok": true,
 "data": {"db": "e2s_demo",
          "tables": [{"name": "01_dim_category", "rows": 20, "cols": 5,
                      "file": "01_dim_category.csv", "sheet": "csv"}],
          "catalog_path": "E:/dify实战/agent-plugins/data/catalog/e2s_demo",
          "catalog_index": ".../catalog/e2s_demo/_index.json",
          "catalog_md_count": 10,
          "total_rows": 203,
          "failed_files": [], "mode": "import", "wrote_db": true},
 "meta": {"elapsed_ms": 8213, "plugin": "e2s", "version": "1.0.0"}}
```

失败：

```json
{"ok": false,
 "error": {"code": "FILE_NOT_FOUND",
           "message": "找不到文件或目录：E:/nope/x.xlsx",
           "hint": "检查路径拼写；路径要用绝对路径，含空格时整条引起来"},
 "meta": {"elapsed_ms": 5, "plugin": "e2s", "version": "1.0.0"}}
```

## 2. catalog 产物

写入 `<catalog_dir>/<db>/`，这是 e2s 和 nl2s 之间唯一的数据交换格式（契约第 7 节）。

```
data/catalog/e2s_demo/
├── _index.json        表级摘要，nl2s 选表的唯一依据（不含字段明细）
├── 00_表间关系.md      JOIN 规则，nl2s 用它做外键补全
├── 01_dim_category.md
├── 02_dim_customer.md
└── ...
```

### _index.json

```json
{
  "db": "e2s_demo",
  "tables": [
    {"name": "02_dim_customer", "rows": 20, "cols": 12,
     "zh_desc": "客户/用户/会员",
     "keywords": ["customer", "客户", "城市", "省份", "性别", "等级", "member"]}
  ]
}
```

### 单表 .md（格式与契约第 7 节 / 现有 catalog 种子文件逐字一致）

```markdown
## 02_dim_customer（20 行）
主键 customer_id

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| customer_id | INT | 客户 ID |  |
| gender | VARCHAR(32) | 性别 | 女、男 |
| city | VARCHAR(32) | 城市 | 深圳 / 广州 |
```

### 00_表间关系.md

```markdown
# 表间关系（JOIN 规则）

- 04_fact_order.customer_id = 02_dim_customer.customer_id
```

> 这个文件的格式不能改：nl2s 的 `selector.load_relations` 用
> `^\s*-\s*(\w+)\.(\w+)\s*=\s*(\w+)\.` 解析它。

## 3. 谁生成什么（LLM 与程序的边界）

| 产物 | 来源 | 说明 |
|---|---|---|
| 表名 / 字段名 / 类型 / 行数 / 全部取值 | **程序**（MySQL 查询） | 唯一事实来源，LLM 不许改 |
| 主键 / 外键 | **程序**（`core.detect_relations` + 唯一性判定） | 不猜，判不出来就不写 |
| `zh_desc` / 字段说明 / `keywords` | 云端 `DeepSeek V4.1 Flash（deepseek-flash）` 生成，失败退回规则 | 见下 |

LLM 返回的表名/字段名必须能在真实结构里命中，否则**整条丢弃**
（`catalog._validate_desc`，逻辑与 `core.apply_database_inference` 一致）。
LLM 不可用 / 超时 / 返回非法 JSON → 自动退回规则词典（`core.guess_column_comment`
+ `catalog.TOKEN_ZH`），catalog 照样能写出来，只是中文说明略糙。

字段类型的推断直接复用 `excel2mysql.py`：
`core.read_excel_robust`（表头探测/合并单元格/合计行/编码）、
`core.profile_column` / `core.profile_table`（类型推断）、
`core.coerce_for_mysql`、`core.drop_and_create`、`core.insert_data`。

## 4. 文件结构

```
plugins/e2s/
├── manifest.json    给主模型看的唯一入口描述（≤60 字 summary，不含表结构）
├── plugin.py        def run(params, ctx) -> 信封；用 pluginlib.validate.guarded 包过，绝不抛异常
├── cli.py           describe / run --params / --params-file / --stdin
├── catalog.py       catalog 生成器（读库 → _index.json + 每表 .md + 00_表间关系.md）
├── _paths.py        sys.path / UTF-8 / excel2mysql 定位（E2S_CORE_DIR 可覆盖）
└── README.md
```

## 5. 已知边界

- **多 sheet 的 Excel**：每个 sheet 建一张表，表名 `<文件名>_<sheet名>`。
- **批量导入的外键关系**：靠 `core.detect_relations` 的「列名实体 ⊆ 父表名」判据，
  对 `01_dim_category.csv` 这种带数字前缀的文件名有效；文件名完全不含业务实体名
  （如 `data1.csv`、`data2.csv`）时检不出关系，catalog 里就没有外键行，但不会报错。
- **inspect 模式不调 LLM**：只探测结构，省一次云端调用。
- **重跑是覆盖**：同名表会 `DROP TABLE` 后重建（`core.drop_and_create` 的既有行为）。

## 增量更新（mode=upsert，2026-11-24）

### 语义（三条硬规则）

1. **冲突键 = 业务主键**：用 `catalog.detect_pk` 同口径推断（列名 `*_id` +
   每行唯一 + 实体对得上表名）。推断不出 → `NO_BUSINESS_KEY` 报错，不猜。
2. **只增改不删**：新文件里没有的旧行**保留**。要删行请用全量覆盖
   （`mode=import`）或人工 DML——这是用户拍板的保守语义。
3. **结构变更拒绝**：列集合/字段类型大类不一致 → `SCHEMA_MISMATCH`，
   要求 `mode=import` 全量覆盖。不自动 ALTER TABLE、不隐式丢列。

### 实现位置

| 层 | 文件:函数 | 作用 |
|---|---|---|
| SQL 原语 | `excel2mysql.py:ensure_unique_key` | 给业务键建 UNIQUE 索引（ON DUPLICATE 的前提）；有 NULL/重复值直接拒绝 |
| SQL 原语 | `excel2mysql.py:upsert_data` | `INSERT ... ON DUPLICATE KEY UPDATE`；写前查 key 集合区分插入/更新数 |
| e2s 编排 | `plugin.py:_check_upsert_shape` | 表存在 + 列集合/类型预检；物理列 `_id/_imported_at` 忽略 |
| e2s 编排 | `plugin.py:_pick_business_key` | 从新文件 DataFrame 推断业务主键 |
| e2s 编排 | `plugin.py:_run_impl` mode=upsert 分支 | 保护表拦截 → 预检 → UNIQUE → upsert → catalog/知识块照常更新 |

### 调用示例

```json
{"path": "data/uploads/2026-11-orders.csv", "db": "sales",
 "table": "04_fact_order", "mode": "upsert"}
```

返回 `tables[0]` 带 `inserted` / `updated` / `key` 三个增量专属字段。
`mode=upsert` 不 DROP 表，`ddl` 字段返回提示字符串。

### 安全护栏

- 保护表（`E2S_PROTECTED_TABLES`）对 upsert **同样生效**——upsert 会覆盖
  已有行字段，不该改其它子系统的状态表。
- 契约级错误（`SCHEMA_MISMATCH`/`NO_BUSINESS_KEY`/`TABLE_PROTECTED`）直接
  返回错误码，**不降级成 `partial:true` 的"成功"**——避免用户误以为更新生效。
- `dry_run=true` 强制降级 `inspect`，upsert 路径一行都不写。

### 批内重复与 NULL 主键（2026-11-24 补充）

用户问"增量有重复数据怎么办"——按主键去重，两层职责分离：

| 情况 | 处理 | 代码位置 |
|---|---|---|
| 主键列重复 | `drop_duplicates(subset=key, keep='last')`：**保留最后一行**（后修订覆盖前记录，文件行序即时间序），丢弃数记入 `tables[0].dedup_dropped` | `plugin.py:_dedup_by_key` |
| 主键为 NULL | **拒绝**（`NO_BUSINESS_KEY`），不静默丢——多个 NULL 在 MySQL UNIQUE 下不冲突，会真的重复入库 | `plugin.py:_dedup_by_key` + upsert 分支 |
| 因重复导致推断不出键 | 不再误报"无主键"：`_pick_business_key` 只按列名/实体判据选键，唯一性交给去重步骤 | `plugin.py:_pick_business_key` |

为什么不在 `detect_pk` 里要求唯一：`detect_pk` 的"唯一性=1"判据用于全量建表时
判断哪个列像主键；增量文件里重复恰恰是要清洗的对象，提前判无主键只会误导用户。

### 实测踩过的 5 个静默 bug（2026-11-24 修复）

走完整 `e2s.run` 链路（真文件 + 真库）才暴露，**都不报错**：

| # | 问题 | 现象 | 修复位置 |
|---|---|---|---|
| A | `_check_upsert_shape` 比 `str(type)`，MySQL `INT` 被 SQLAlchemy 读成 `INTEGER()` | upsert 100% 报「类型不一致」 | `plugin._type_family()` |
| B | 同上，`TEXT COLLATE utf8mb4_unicode_ci` 的 collation 没剥 | 含 TEXT 列的表仍被拦 | 同上 |
| C | `coerce_for_mysql` 数值列一律 float，`str(1.0)≠str(1)` | 3 改 1 增报成 4 增 0 改 | `core._key_norm()` |
| D | `part.iloc[ridx][col]` 让行 Series 提升成 float64 | 18 位 ID 写进库变成别的数 | `insert_data`/`upsert_data` 改列式取值 |
| E | `build_df` 里 `body.ffill()` 全表前向填充 | **所有空单元格被上一行值填掉** | `core._fill_merged_cells()`，只填 openpyxl 报的真实合并区 |

回归：`plugins/e2s/tests/test_precision_and_key.py`（20 项）。

### 人工上传的正确用法

| 做法 | 结果 |
|---|---|
| 默认 `mode=import`（整份覆盖） | ✅ 最稳，幂等，不依赖主键 |
| `mode=upsert` + **首次就用 `table=` 锁表名** | ✅ 增量增改，只增不删 |
| 文件名带日期但不传 `table` | ⚠️ 表名跟着文件名走，下次换日期报「表不存在」；按提示 import 会建出第二张表 |
| 表名不含业务实体（`数据.xlsx`、`mix3`） | ⚠️ `NO_BUSINESS_KEY`：主键推断要求表名实体 ≈ 主键前缀，用 `order_*` / `fact_order` |
| Excel 存 18 位 ID | ❌ Excel 数值精度上限 15 位，文件里就已经坏了。长 ID 用 CSV 或文本列 |
| 表里有空单元格 | ✅ 写成 NULL（修复前会被上一行值填掉） |
| 源文件删行后 upsert | ⚠️ 旧行保留（设计如此），要镜像请用 import |

**表名锁死、文件名带实体、长 ID 别用 Excel、缺行用 import。**

仍在的边界（见 `docs/增量更新-问题审查与API局限-20261124.md` §1）：
P0-1 第二个 UNIQUE 索引会命中错行、P0-3 分块中间失败留半写入、
P0-4 建索引失败报 `PARSE_FAILED` 错误码误导、P1-3 只增不删。
