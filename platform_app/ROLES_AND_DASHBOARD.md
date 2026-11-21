# 角色与数据看板

> 不同部门用不同能力，老板能看全局。

## 为什么按角色控制插件（而不是改提示词）

提示词能被"哄"出来，代码不能。

做法：**在主 LLM 决策之前就把插件清单裁掉**——模型根本看不到没权限的插件。

```
用户指令 + 角色
   ↓
rbac.allowed_plugins(role)  →  ['nl2s']
   ↓
orchestrator.handle(only_plugins=['nl2s'])
   ↓
决策 prompt 里只有 nl2s，dml / e2s 完全不可见
```

这比"先让模型选、再事后拦截"更安全：模型不会因为看得见但不给用而反复尝试，
也不会编出"系统检测到安全风险"这种话。

## 角色矩阵

| 角色 | 可用插件 | 可看页面 | 可做写操作 |
|---|---|---|---|
| **boss（老板）** | e2s / nl2s / dml / kb | 对话 / 数据看板 / 写操作审计 / 沉淀查询 | 全部 |
| **analyst（数据分析）** | nl2s / kb | 对话 / 数据看板 | 无 |
| **cs（客服）** | nl2s / kb | 对话 | 无 |
| **ops（运营）** | nl2s / dml / kb | 对话 / 写操作审计 | order_ship / order_remark_append / refund_finish |

> `kb` 是只读检索（制度/流程/文档）；导入文档会写库，仍必须过人工确认闸门。

默认账号（无登录系统前靠前端切换身份）：

| ID | 姓名 | 部门 | 角色 |
|---|---|---|---|
| u_boss | 张总 | 管理层 | boss |
| u_analyst | 李分析 | 数据分析部 | analyst |
| u_cs | 王客服 | 客服部 | cs |
| u_ops | 赵运营 | 运营部 | ops |

## 四层权限拦截

| 层 | 做什么 | 位置 |
|---|---|---|
| 1 | **插件可见性**：决策前裁掉无权限插件 | `orchestrator.handle(only_plugins=)` |
| 2 | **越权兜底**：LLM 若仍选了不该用的，拦下 | `server.handle_chat` |
| 3 | **写意图预判**：没 dml 权限却在要求写 → 直接拒绝 | `_looks_like_write()` |
| 4 | **模板级权限**：有 dml 权限但模板不在白名单 → 拒绝 | `rbac.can_run_task()` |

第 3 层为什么必要：LLM 看不到 dml 时会自己编一段回答（实测输出
"系统检测到潜在的安全风险…"），既不准确也不可追踪。用确定性规则先判，
给出明确拒绝并留审计。

## 数据看板（老板视角）

### 五个模块

| 模块 | 回答的问题 | 有什么用 |
|---|---|---|
| **总览卡片** | 总调用 / 成功率 / 平均耗时 / 平均 prompt | 一眼看系统健康度 |
| **插件使用分布** | 哪个插件用得多、成功多少、平均多久 | 发现闲置或高负载能力 |
| **各部门使用情况** | 哪个部门在用、用多少 | 发现"这个部门从来不用"的推广缺口 |
| **高频问题 → 沉淀** | 哪些问题被反复问 | **可以直接沉淀成固化查询**，省 token、更稳定 |
| **失败原因归类** | 为什么失败 | 直接指向该改哪里 |
| **意图热点** | 大家在问什么类型 | 业务关注点分布 |

### 关键设计：高频问题不是用来看的，是用来**沉淀**的

单纯的"哪个问题查得多"排行榜没有行动价值。
所以每条高频问题后面带一个「沉淀」按钮：

```
高频问题「每个城市有多少订单」出现 8 次
   → 点沉淀 → 存入 saved_query
   → 后续可以做成 dml 固化模板（或 nl2s 的缓存查询）
   → 从 每次 7 秒 变成 每次 <1 秒
```

### 失败原因归类直接指向行动

| 错误码 | 含义 | 该做什么 |
|---|---|---|
| `SQL_FAILED` | SQL 执行报错 | catalog 缺字段说明 |
| `NO_SCHEMA_FOUND` | 检索不到相关表 | 补充 catalog 关键词 |
| `AFFECTED_MISMATCH` | 乐观锁拦截（被并发改过） | 正常保护，不用改 |
| `PERMISSION_DENIED` | 权限不足 | 正常保护，不用改 |
| `BAD_PARAMS` | 参数不合法 | 检查 alias 表 |

## 写操作审计（老板/运营可看）

倒序列出所有写操作：时间、动作、插件、成功与否、详情（含已绑定的参数）。

配合 dml 的 `_dml_audit` 表，形成双层留痕：

| 层 | 记什么 |
|---|---|
| `_dml_audit`（业务库） | SET 后的实际参数、影响行数 |
| `audit`（平台库） | 谁确认的、什么时候、成功与否 |

## 数据模型

```
users        id/name/dept/role
usage_log    user_id/dept/role/plugin/intent/question/ok/error_code/elapsed_ms/llm_hops
audit        session_id/plugin/action/params/ok/detail/elapsed_ms
saved_query  title/db/sql_text/question/hits/created_by
```

`intent` 是归一化后的意图标签，用于统计：

```
query:order / query:customer / query:product / query:sales
query:refund / query:review / query:geo / query:category
write:order_ship / write:order_remark_append ...
denied:write
```

## 实测

```
客服查数        → ok=true,  plugin=nl2s
客服写操作      → denied=true, reason=no_write_permission
老板写操作      → needs_confirm=true, would_affect=1
老板确认执行    → ok=true, affected=1
看板总览        → 总调用/成功率/按插件/按部门 全部有数据
```

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/users` | 用户列表 |
| GET | `/api/role?user=<id>` | 该用户的权限视图 |
| GET | `/api/stats/summary?days=30` | 总览 |
| GET | `/api/stats/questions?days=30` | 高频问题 |
| GET | `/api/stats/failures?days=30` | 失败原因 |
| GET | `/api/stats/intents?days=30` | 意图热点 |
| GET | `/api/audit/writes` | 写操作审计 |
| GET/POST/DELETE | `/api/saved` | 沉淀查询 |

## 边界

| 边界 | 说明 |
|---|---|
| 无登录 | 前端切身份，未做认证。上生产要接 SSO |
| 角色硬编码 | 在 `rbac.py` 里，改权限要改代码 |
| 意图预判是关键词规则 | 宁可漏判不误伤；漏判会走正常流程 |
| 沉淀未自动执行 | 只是记录，转成固化模板需人工确认 |