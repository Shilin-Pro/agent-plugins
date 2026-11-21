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
