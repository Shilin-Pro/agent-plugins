# Agent 调度平台

> 用户说人话 → 主 LLM 决策 → 调度插件 → 人工确认写操作 → 回答

## 启动

```powershell
$env:PYTHONIOENCODING="utf-8"
cd E:\dify实战\agent-plugins
& "E:\dify实战\excel2mysql\.venv\Scripts\python.exe" -m platform_app.server
# 打开 http://127.0.0.1:8800
```

改端口：`$env:PLATFORM_PORT="9090"`

## 登录

两种方式：**快捷进入**（本机默认开启，点老板/分析/客服/运营直接进）和
**口令登录**。登录后点侧栏 🔑 可自助设置口令（≥6 位，不要求大小写/符号）。
对外部署时设 `PLATFORM_DEMO_LOGIN=0` 关闭快捷登录。

页面会先要求登录。身份由**服务端会话**决定，请求体里的 `user_id` 一律忽略。

| 账号 | 角色 | 能做什么 |
|---|---|---|
| `u_boss` | 老板 | 全部插件 + 全部页面 |
| `u_analyst` | 数据分析 | 查数 + 制度文档（nl2s / kb） |
| `u_cs` | 客服 | 查数 + 制度问答（nl2s / kb） |
| `u_ops` | 运营 | 查数 + 三个写模板 + 制度文档（nl2s / dml / kb） |

口令来源按优先级：环境变量 `PLATFORM_DEFAULT_PASSWORD` → `.env` → 首次建库随机生成并落盘。
口令以 PBKDF2-SHA256 哈希入库，不存明文，也没有公开默认值。
已有库要改口令：改配置后执行 `python -m platform_app.server --reset-passwords`；
启动时会自检「配置口令能否登录 boss」，不一致会打印明确告警。

> 这是把「无鉴权」补成「有鉴权」，不是最终形态。接企业 SSO（OIDC / 企业微信）
> 时替换 `platform_app/auth.py` 的登录入口即可，会话与权限模型不用动。

## 架构

```
浏览器
   |  HTTP
   v
+-------------------+     +------------------+
|  platform_app     |---->|  orchestrator    |  主 LLM：决策 + 总结
|  server.py        |     +--------+---------+
|                   |              |
|  - 会话 (SQLite)  |       +------+------+------+
|  - 审计           |       v      v      v
|  - 人工确认闸门   |     e2s   nl2s    dml
+-------------------+   (导入) (查数) (固化写)
```

## 四条硬规则

| 规则 | 实现 |
|---|---|
| **写操作必须人工确认** | `gate.py`：dml 的调用不直接执行，返回待确认卡片；点了确认才真写 |
| **写操作默认预演** | dml `dry_run=true`，前端展示「会影响几行」 |
| **读操作不碰写** | nl2s 的 guard 挡住所有 INSERT/UPDATE/DELETE |
| **全部留痕** | 每次决策、执行、确认、取消都写 `audit` 表 |

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 前端页面 |
| GET | `/api/health` | 插件清单 + 写插件列表 |
| GET | `/api/sessions` | 会话列表 |
| POST | `/api/sessions` | 新建会话 |
| GET | `/api/sessions/<id>` | 会话消息 |
| DELETE | `/api/sessions/<id>` | 删除会话 |
| POST | `/api/chat` | **核心**：发消息 |
| GET | `/api/pending` | 待确认写操作 |
| POST | `/api/confirm/<pid>` | 确认执行 |
| POST | `/api/cancel/<pid>` | 取消 |
| GET | `/api/audit` | 审计流水 |
| GET | `/api/sessions/<id>/traces` | 会话轮次轨迹 |
| GET | `/api/sessions/<id>/export?format=md\|jsonl` | 导出会话记录 |
| POST | `/api/login/demo` | 本机快捷登录：`{role}` 直接进（仅 127.0.0.1） |
| GET | `/quick?role=boss` | 书签式快捷登录，可直接收藏 |
| POST | `/api/password` | 登录后自助设口令：`{new_password, confirm}`，≥6 位 |

## 实测链路（本机）

### 读操作

```
POST /api/chat {"text":"excel_import 库里一共有多少个客户"}
→ ok=true plugin=nl2s
→ answer: excel_import 库中共有 20 个客户
```

### 写操作（需确认）

```
POST /api/chat {"text":"给订单 3001 加个备注：客户要求周末送货"}
→ needs_confirm=true
→ pending.task = order_remark_append
→ pending.preview.would_affect = 1

POST /api/confirm/<pid>
→ ok=true, affected=1
→ 审计: write_confirmed ok=1
```

### 乐观锁生效示例

```
POST /api/confirm/<pid>   # 对已发货订单重复发货
→ ok=false code=AFFECTED_MISMATCH
→ "预期影响 [1] 行，实际 0 行，已回滚"
→ 审计: write_confirmed ok=0
```

## 三种回答形态

| 场景 | 返回 | 前端表现 |
|---|---|---|
| 闲聊/问能力 | `needs_confirm` 无 | 直接显示回答 |
| 查数 | `plugin=nl2s` | 显示表格/结论 + 插件标签 |
| 写库 | `needs_confirm=true` | 黄色确认卡片 + 确认/取消按钮 |

## 数据存储

`data/platform/platform.db`（SQLite，WAL 模式）：

| 表 | 内容 |
|---|---|
| `sessions` | 会话（id/标题/时间）|
| `messages` | 消息（角色/内容/元数据 JSON）|
| `audit` | 审计（插件/动作/参数/成功与否/耗时）|

`messages.meta` 里存了决策轨迹、信封、时序，前端展开时用。

## 目录

```
platform_app/
├── server.py     HTTP 服务 + 业务编排
├── store.py      SQLite 存储
├── gate.py       人工确认闸门
└── index.html    前端（单文件，零依赖）
```

## 已知边界

| 边界 | 说明 |
|---|---|
| 单机单进程 | 待确认队列已落 SQLite（`confirm_task`），重启不丢；但**多实例**仍需换共享存储/Redis，进程内 `CLARIFY`/登录限速/熔断状态也不跨实例 |
| 登录 | 已改为服务端会话（HttpOnly + SameSite=Strict Cookie）；仍是本地口令，未接 SSO；改密会撤销该账号全部会话 |
| 演示快捷登录 | 默认开，但只对"回环来源 + 本机 Host + 非反代 + 非跨站"生效；对外部署必须设 `PLATFORM_DEMO_LOGIN=0` |
| 无流式输出 | 一次请求等完整结果（指标/缓存路径毫秒级，LLM 路径 10~20s）|
| 写操作需前端点确认 | 没有做「记住确认」或批量确认 |
| 单条消息上限 | 默认 4000 字（`PLATFORM_MAX_TEXT_CHARS`），防止单请求把 prompt 成本放大 10 倍 |
| SQLite 单写者 | 已用单长连接 + 锁 + busy_timeout；更高并发要迁 PostgreSQL |