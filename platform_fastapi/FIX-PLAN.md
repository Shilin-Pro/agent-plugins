# FastAPI 迁移缺陷修复路线（FIX-PLAN）

> 目标：把验收报告里的 P0/P1 缺陷修掉，同时保证**旧 `platform_app/server.py` 行为不变**。
> 原则：一次只动一层；每阶段有独立验证；任何一步失败都能单独回滚。

## 0. 安全边界

- 改动前备份：`C:\Users\Lenovo\AppData\Local\Temp\agent_plugins_backup_20261123_1045\`
  （含 `platform_fastapi/` 与 `platform_app/`）。
- 旧服务只允许两类改动：
  1. `DATA_DIR` 支持 `PLATFORM_DATA_DIR`（1 行，便于隔离测试）；
  2. 不新增业务分支、不改函数签名。
- `plugins/`、`orchestrator/` 不动。
- 每阶段结束跑：`python run_all_tests.py`（基线 46/46）+ `scripts/smoke_test.py`（新增）。

## 1. 阶段与依赖

```
Phase 1 契约/鉴权/安全（纯 platform_fastapi）
   ├─ 1.1 PendingListOut / PatternListOut 顶层结构
   ├─ 1.2 stats/* 补 dashboard 权限；audit/writes 补 audit；DELETE saved 补 saved
   ├─ 1.3 补 POST /api/saved
   ├─ 1.4 改密契约（confirm/old_password）
   ├─ 1.5 /api/login/demo Header 大小写 + /quick 加固 + 审计
   └─ 1.6 CSRF 中间件
        │
Phase 2 对话链路（依赖 1）
   ├─ 2.1 失败轮次落 trace
   ├─ 2.2 自学习路由接回 /api/chat（复用 legacy bridge）
   ├─ 2.3 demo 模式落消息 + trace
   └─ 2.4 旧后端 SSE 阶段事件（不 fakery，只标真实边界）
        │
Phase 3 六个 501（依赖 1.6/2.2）
   ├─ 3.1 legacy_bridge（无 socket Handler 适配器）
   ├─ 3.2 import preview/commit
   ├─ 3.3 knowledge stats/rebuild
   ├─ 3.4 learning approve
   └─ 3.5 kb promote（原生实现）
        │
Phase 4 回归
   ├─ 4.1 smoke（新服务）
   ├─ 4.2 46 套件（旧服务）
   └─ 4.3 同库双跑关键 GET 对比
```

**为什么这个顺序**：Phase 1 不改业务链路，先把"前端读不到/越权/改密坏了"消掉；
Phase 2 才碰 `/api/chat`；Phase 3 最后碰导入与知识写操作，因为它们最重、最需要 1.6 的 CSRF 与 2.2 的学习链路先稳定。

## 2. 关键设计决定

### 2.1 单一 Store 实例

`deps.store()/gate()/cache()/throttle()` 改为返回 `platform_app.server` 的
`STORE/GATE/CACHE/LOGIN`，不再新建第二套。原因：

- 新路由 `/api/pending` 与旧 `do_confirm` 必须看到同一份确认队列；
- 两个 `Store` 各自持 `RLock`，同一 SQLite 文件并发写时进程内锁失效；
- 改 `PLATFORM_DATA_DIR` 时数据库不会分叉。

代价：`deps` 首次调用会 import `platform_app.server`（启动时预热一次）。
`DATA_DIR` 增加 `PLATFORM_DATA_DIR` 支持（1 行），保证测试仍可隔离。

### 2.2 legacy bridge（Phase 3）

`app/services/legacy_bridge.py` 用 `Handler` 子类适配器复用
`_import_preview/_import_commit/_learning_turn/_learning_approve/_knowledge_stats/_knowledge_rebuild`：

- 不调用 `BaseHTTPRequestHandler.__init__`（不绑定 socket）；
- 只覆写 `_send_json` 捕获 `(payload, status)`；
- 每次调用新建实例，线程安全；
- 不改旧方法一行，行为与旧服务**同源**。

这是"先保真、再抽象"的过渡层。等 6 条端点稳定后，再把这些方法抽成
`platform_app/services/*.py` 纯函数，bridge 即可删除。

### 2.3 响应信封兼容

迁移期只加不减：

- `/api/pending` → `{"pending": [...]}`（不再返回裸数组）；
- `/api/kb/patterns` → `{"items": [...], "db": ...}`；
- `PatternOut` 增加 `scope/created_at`，不再裁字段。

### 2.4 自学习

`chat_service.try_learning()` 复刻旧 `do_POST /api/chat` 的拦截顺序：
进行中卡片（clarifying/pending/needs_human）→ 取消 → 新纠错识别 →
`_learning_turn`。命中则直接返回学习结果，不再进 `handle_chat`。
非流式与流式共用同一函数。

## 3. 每阶段的验证清单

| 阶段 | 验证 |
|---|---|
| 1 | 匿名 `/api/stats/questions`=401；analyst `/api/audit/writes`=403；ops `/api/learning/pending`=200；`/api/password` 带 `confirm`=200；`/api/login/demo`=200；`/api/pending` 有 `pending`；`/api/kb/patterns` 有 `items`；`POST /api/saved`=200；跨站 POST=403 |
| 2 | `/api/chat` 失败时 `turn_trace` 有记录；纠错口令返回 `learning_card`；demo 会话刷新后有 messages；SSE 仍 TTFB<1s |
| 3 | 6 条端点不再 501：非法参数分别返回 400/404/409；`/api/import/preview` 对坏批次返回 400；`/api/knowledge/stats` 200 |
| 4 | 46/46 旧套件；smoke 全绿；关键 GET 与旧服务逐字段一致 |

## 4. 回滚

| 出问题的位置 | 回滚方式 |
|---|---|
| 单个 router | 从备份目录恢复该文件 |
| `deps.py` 单例 | 恢复 `deps.py`，新路由回到独立 Store（会重新出现 P1-7，但不影响启动） |
| `server.py` 的 1 行 | 删除 `os.environ.get("PLATFORM_DATA_DIR") or` |
| 整个迁移 | `rm -rf platform_fastapi && cp -r <backup>/platform_fastapi .` |

## 5. 完成标准

- 验收报告的 8 个 P0 全部关闭；
- P1 中安全类（audit/writes、DELETE saved、CSRF、ops learning）全部关闭；
- 6 个 501 全部落地（e2s 真实导入需人工/DB 环境，至少 wiring 与错误码正确）；
- 旧服务 46/46 套件通过；
- 新服务 smoke 全绿，SSE 首字节 <1s；
- `MIGRATION.md` 数字与实际一致（34+6+1 → 40+1，或修复后的最终数字）。

## 6. 执行结果（2026-11-23）

| 项 | 结果 |
|---|---|
| smoke_test.py | 37/37 通过 |
| 服务层 unittest | 8/8 通过 |
| run_all_tests.py | 46/46 通过（与改动前一致） |
| 路由 | 42 operations，无 501/405 |
| SSE demo | 首字节 12ms / 总 1.68s |
| 旧服务改动 | 仅 `server.py` DATA_DIR 一行 + requirements |

六个端点里，`import/preview` 在本机跑到了真实 e2s inspect（因当前解释器
缺 pandas 返回 400，属环境问题，不是接线问题）；`import/commit` 需要
MySQL/e2s 环境才能做真实建表验证，本轮只验证了错误码与二次确认分支。

