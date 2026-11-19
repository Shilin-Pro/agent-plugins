# 插件契约（Plugin Protocol）v1

> 这是 e2s 和 nl2s 的唯一接口标准。两个插件互相不 import 对方，只依赖本契约。
> 主 LLM 只读 `manifest.json`，永远不读插件源码。

## 1. 目录约定

```
agent-plugins/
├── pluginlib/          共享库：契约实现（薄，只有协议，没有业务）
├── plugins/
│   ├── e2s/            Excel/CSV → MySQL 表
│   └── nl2s/           自然语言 → SQL → 执行 → 结果行
├── orchestrator/       主 LLM 调度器（只认 manifest，不认插件内部）
└── data/               运行时产物（catalog、上传、日志）
```

每个插件目录必须包含：

| 文件 | 必需 | 作用 |
|---|---|---|
| `manifest.json` | 是 | 给主 LLM 看的唯一入口描述 |
| `plugin.py` | 是 | `def run(params, ctx) -> dict` |
| `cli.py` | 是 | 独立可运行的命令行入口 |

## 2. manifest.json

主 LLM 的 tool schema 直接由它生成。**必须短** —— 它每次请求都进上下文。

```json
{
  "name": "nl2s",
  "version": "1.0.0",
  "summary": "把中文问题转成 SQL，在指定库执行，返回结果行。",
  "when_to_use": "用户问数据、要指标、要榜单、要对比时用这个。",
  "when_not_to_use": "用户要导入表格时用 e2s，不要用这个。",
  "params": {
    "db":        {"type": "string", "required": true,  "desc": "数据库名"},
    "question":  {"type": "string", "required": true,  "desc": "用户原话，不要改写"},
    "max_rows":  {"type": "integer","required": false, "desc": "返回行数上限，默认 100"}
  },
  "returns": "rows: list[dict]，加 sql 和 table_used",
  "examples": [
    {"params": {"db": "excel_import", "question": "每个城市的订单数"}}
  ]
}
```

**硬约束**：

- `summary` ≤ 60 字，`when_to_use` / `when_not_to_use` 各 ≤ 40 字
- `params` 每个参数都必须有 `desc` 和 `required`
- **manifest 里绝对不放表结构、SQL 示例、业务规则** —— 那些走 catalog，走检索

## 3. 调用契约

```python
def run(params: dict, ctx: dict) -> dict
```

- `params`：已按 manifest 校验过（必填齐全、类型正确）
- `ctx`：运行时上下文，见下

```python
ctx = {
  "data_dir": "E:/dify实战/agent-plugins/data",
  "catalog_dir": "E:/dify实战/agent-plugins/data/catalog",
  "timeout_s": 120,
  "dry_run": False,
  "trace": <callable>,   # 可选，记录一行日志
}
```

## 4. 返回信封（两个插件必须一致）

```python
# 成功
{"ok": True,
 "data": {...},                 # 插件自定义，见各自 manifest 的 returns
 "meta": {"elapsed_ms": 812, "plugin": "nl2s", "version": "1.0.0"}}

# 失败
{"ok": False,
 "error": {"code": "TABLE_NOT_FOUND",
           "message": "库里没有 03_dim_product 这张表",
           "hint": "先调 e2s 导入，或检查 db 参数"},
 "meta": {"elapsed_ms": 12, "plugin": "nl2s", "version": "1.0.0"}}
```

**规则**：

1. `run()` **绝不抛异常**。所有异常都在插件内部转成 `ok:false`。
2. `error.code` 用大写蛇形，`error.hint` 必须是一句**可执行**的建议。
3. `data` 里不允许放大对象（结果集默认上限 100 行）。

### 错误码总表

| code | 含义 | 谁来处理 |
|---|---|---|
| `BAD_PARAMS` | 参数缺失/类型错 | 主 LLM 改参数重试 |
| `FILE_NOT_FOUND` | 上传文件不存在 | 问用户 |
| `UNSUPPORTED_FORMAT` | 不是 xlsx/xls/csv | 问用户 |
| `PARSE_FAILED` | 文件解析不出表头 | 问用户 |
| `DB_UNAVAILABLE` | 连不上 MySQL | 运维 |
| `TABLE_NOT_FOUND` | 表不存在 | 主 LLM 查 catalog |
| `SQL_UNSAFE` | 生成的不是单条 SELECT | 插件内部重写一次 |
| `SQL_FAILED` | SQL 执行报错 | 插件内部纠错一次 |
| `NO_SCHEMA_FOUND` | 检索不到相关表 | 换关键词 |
| `TIMEOUT` | 超时 | 主 LLM 提示用户 |
| `INTERNAL` | 兜底 | 记日志 |

## 5. CLI 契约（独立可运行）

两个插件的命令行必须完全一致：

```bash
python -m plugins.e2s.cli describe                    # 打印 manifest
python -m plugins.e2s.cli run --params '{"path":"x.xlsx","db":"mydb"}'
python -m plugins.e2s.cli run --params-file p.json
echo '{...}' | python -m plugins.e2s.cli run --stdin
```

- stdout **只输出一行合法 JSON**（结果信封），其余日志走 stderr
- 退出码：`0` 成功 / `2` 参数错误 / `3` 运行错误

## 6. 职责边界（防冗余，这是硬约束）

| | e2s | nl2s |
|---|---|---|
| 读 Excel/CSV | ✅ | ❌ |
| 建表 / 灌数 | ✅ | ❌ |
| 生成 catalog 元数据 | ✅ | ❌ |
| 读 catalog | 只写结果 | ✅ 读 |
| 自然语言 → SQL | ❌ | ✅ |
| 执行 SELECT | ❌ | ✅ |
| 连 MySQL 的代码 | 建表用 | 查询用（只读） |

**`nl2s` 不许解析 Excel。`e2s` 不许生成 SQL。** 两边都不许复制对方的清洗逻辑。

## 7. catalog：两个插件之间唯一的数据交换格式

`e2s` 导入完成后写 `data/catalog/<db>/`：

```
data/catalog/excel_import/
├── _index.json          {tables: [{name, rows, cols, zh_desc, keywords}]}
├── 01_dim_category.md   单表文档（给检索用，不含业务规则）
├── 02_dim_customer.md
└── ...
```

`_index.json` 是 nl2s 做表选择的唯一依据。**不含字段明细**，只有表级摘要，
这样 nl2s 选表时只需读几百 token。

单表 `.md` 格式固定：

```markdown
# 03_dim_product（20 行）
主键 product_id
外键 category_id→01_dim_category

| 字段 | 类型 | 说明 | 取值 |
|---|---|---|---|
| product_id | INT | 商品 ID |  |
```

## 8. 调度耗时预算

主 LLM 一次完整调度只允许两跳：

```
用户 → [主LLM 选插件] → [nl2s: 选表 + 生成SQL + 执行 + 可选纠错] → [主LLM 总结]
```

预算：

| 环节 | 预算 |
|---|---|
| manifest 注入 | < 300 token |
| nl2s 选表 | < 200ms，**不许调 LLM** |
| SQL 生成 prompt | < 2000 字符（只含选中的 1~3 张表） |
| 纠错重试 | 最多 1 次 |

## 9. 安全红线

1. 只允许 `SELECT`，SQL 提交前必须过白名单校验
2. 强制补 `LIMIT`（缺省 100）
3. 禁止多语句（`;` 分割后必须只有 1 条）
4. 禁止 `INTO OUTFILE` / `LOAD_FILE` / `SLEEP` / `BENCHMARK`
5. 插件不得把 API key 写进返回结果或日志