# http.server → FastAPI 迁移图

> 目标不是"用上 FastAPI"，而是**换传输层、不动领域**：
> `platform_app/`（store / gate / qcache / auth / rbac / transcript）、
> `plugins/`、`orchestrator/` 不改业务逻辑；新框架只负责 HTTP 语义。
> 唯一一处旧代码改动：`server.py` 的 `DATA_DIR` 支持 `PLATFORM_DATA_DIR`
> （1 行，便于测试/双跑隔离；不设置时行为完全不变）。

## 一、分层（一眼看出谁该写在哪）

```
platform_fastapi/
├── run.py                    启动：固定 workers=1（原因见 §5）
└── app/
    ├── main.py               装配：中间件 → 异常 → 路由 → 页面
    ├── core/                 与业务无关的横切能力
    │   ├── config.py         配置：env > .env > 默认（与旧 _env_int 同语义）
    │   ├── errors.py         AppError 体系 + 422→400（保住前端契约）
    │   ├── envelope.py       {"ok": bool} 信封，迁移期线格式不变
    │   ├── security.py       Cookie 会话依赖 / 角色 / 页面权限 / 直连 IP
    │   ├── csrf.py           同源校验（复刻旧 _cross_site，防 CSRF）
    │   ├── jsonx.py          与旧 _send_json 对齐的 JSON 响应（default=str）
    │   ├── concurrency.py    并发闸门（等价 BoundedHTTPServer）+ SSE 独立配额
    │   └── sse.py            阻塞函数 → SSE 的桥（线程 + 队列 + 心跳 + 取消）
    ├── api/
    │   ├── deps.py           进程级单例（Store/Gate/Cache/限速）
    │   └── routers/          ← 只有这一层知道 URL
    │       ├── auth.py       7 条：登录/登出/身份/账号/改密/探活
    │       ├── chat.py      11 条：问答(+SSE)/会话/待确认/导出
    │       ├── dataset.py    4 条：库列表/导入三件套
    │       ├── knowledge.py 11 条：沉淀/缓存/知识库/自学习
    │       └── admin.py      9 条：审计/统计/常用查询（含 POST /saved）
    ├── schemas/              Pydantic：请求严格、响应宽松
    └── services/             ← 只有这一层知道业务流程
        ├── chat_service.py   前置校验 / 落盘 / 阶段编排 / 自学习路由
        └── legacy_bridge.py  过渡层：无 socket 复用旧 Handler 端点实现
```

**判据**：`routers/` 里出现 `if 状态 == ...` 就是分错层了；
`services/` 里出现 `Request` / `status_code` 也是分错层了。

## 二、42 条 API 路由的落点（另加 `/`、`/quick` 两个页面）

行号对应当前 `platform_app/server.py`。

| 旧位置 | 方法 + 路径 | 新落点 | 状态 |
|---|---|---|---|
| L2436 | GET `/` | `main.py` FileResponse | ✅ |
| L2438 | GET `/quick` | `main.py` 带 Cookie 重定向 | ✅ |
| L2456 | GET `/api/health` | `auth.py` | ✅ |
| L2466 | GET `/api/users` | `auth.py` | ✅ |
| L2514 | GET `/api/role` | `auth.py` | ✅ |
| L2604 | POST `/api/login` | `auth.py` | ✅ |
| L2642 | POST `/api/login/demo` | `auth.py` | ✅ |
| L2644 | POST `/api/logout` | `auth.py` | ✅ |
| L2656 | POST `/api/password` | `auth.py` | ✅ |
| L2679 | POST `/api/chat` | `chat.py` → `chat_service.run_turn` | ✅ |
| — | POST `/api/chat/stream` | `chat.py` → SSE | 🆕 新增 |
| L2475 | GET `/api/sessions` | `chat.py` | ✅ |
| L2676 | POST `/api/sessions` | `chat.py` | ✅ |
| L2495 | GET `/api/sessions/{sid}` | `chat.py` | ✅ |
| L2862 | DELETE `/api/sessions/{sid}` | `chat.py` | ✅ |
| L2483 | GET `/api/sessions/{sid}/traces` | `chat.py` | ✅ |
| L2487 | GET `/api/sessions/{sid}/export` | `chat.py`（`filename*=UTF-8''`） | ✅ |
| L2501 | GET `/api/pending` | `chat.py` | ✅ |
| L2821 | POST `/api/confirm/{pid}` | `chat.py` → `do_confirm` | ✅ |
| L2824 | POST `/api/cancel/{pid}` | `chat.py` → `do_cancel` | ✅ |
| L2512 | GET `/api/dbs` | `dataset.py` | ✅ |
| L2582 | POST `/api/import/upload` | `dataset.py`（裸 body/multipart 双兼容） | ✅ |
| L2661 | POST `/api/import/preview` | `dataset.py` → `legacy_bridge` | ✅ |
| L2673 | POST `/api/import/commit` | `dataset.py` → `legacy_bridge` | ✅ |
| L2543 | GET `/api/kb/patterns` | `knowledge.py` | ✅ |
| L2842 | DELETE `/api/kb/patterns/{pid}` | `knowledge.py` | ✅ |
| L2551 | GET `/api/kb/stats` | `knowledge.py` | ✅ |
| L2554 | GET `/api/kb/lookup` | `knowledge.py` | ✅ |
| L2560 | GET `/api/kb/candidates` | `knowledge.py` | ✅ |
| L2564 | GET `/api/kb/harvest` | `knowledge.py`（boss 专享） | ✅ |
| L2775 | POST `/api/kb/promote` | `knowledge.py`（原生实现，过 guard） | ✅ |
| L2540 | GET `/api/knowledge/stats` | `knowledge.py` → `legacy_bridge` | ✅ |
| L2663 | POST `/api/knowledge/rebuild` | `knowledge.py` → `legacy_bridge` | ✅ |
| L2534 | GET `/api/learning/pending` | `knowledge.py` | ✅ |
| L2668 | POST `/api/learning/approve` | `knowledge.py` → `legacy_bridge` | ✅ |
| L2507 | GET `/api/audit` | `admin.py` | ✅ |
| L2530 | GET `/api/audit/writes` | `admin.py` | ✅ |
| L2518 | GET `/api/stats/summary` | `admin.py` | ✅ |
| L2521 | GET `/api/stats/questions` | `admin.py` | ✅ |
| L2524 | GET `/api/stats/failures` | `admin.py` | ✅ |
| L2527 | GET `/api/stats/intents` | `admin.py` | ✅ |
| L2532 | GET `/api/saved` | `admin.py` | ✅ |
| L2858 | DELETE `/api/saved/{qid}` | `admin.py` | ✅ |
| L2815 | POST `/api/saved` | `admin.py` | ✅ |
| — | POST `/api/learning/withdraw`（新增，2026-11-23） | `knowledge.py` → `legacy_bridge` | ✅ |
| — | GET `/api/learning/confirmed`（新增，撤回列表数据源） | `knowledge.py` | ✅ |

统计：**41 条旧端点已迁 + 3 条新增（`/api/chat/stream`、
`/api/learning/withdraw`、`/api/learning/confirmed`）= 44 条**，
不再有 501 占位，也不缺 `POST /api/saved`。

`/api/learning/withdraw` 是迁移期之后新增的能力（不是旧端点的映射）：
撤销一次审批的正确动作。它删向量块（`heading=card:<id>`）+ 让相关沉淀
失效 + 消费原变更流水；`/api/learning/rollback` 只恢复 SQL 四字段、
撤不掉向量库里的规则块，已收敛为运维/脚本用途（无前端入口）。

六个"最后迁"的端点
（`import/preview|commit`、`knowledge/stats|rebuild`、`learning/approve`、
`kb/promote`）当前通过 `services/legacy_bridge.py` 复用旧 Handler 实现：
不复制逻辑、不改旧方法，先保证行为同源。等把
`_import_* / _learning_* / _knowledge_*` 抽成 `platform_app/services/*.py`
纯函数后，bridge 即可删除。

## 三、SSE：把阻塞函数变成事件流

```
浏览器 fetch(POST /api/chat/stream)
   │
   ▼
chat.py: prepare_turn()  ← 开流前校验，失败还能回 400/403
   │
   ├─ StreamingResponse
   │     └─ sse.stream_blocking(work)          ← 事件循环只负责转发
   │           ├─ 线程 A: work() → 事件队列
   │           │      └─ handle_chat(...)      ← 阻塞 15s，不占事件循环
   │           └─ 每 15s 无事件 → ": ping"     ← 防 nginx 60s 切流
   │
   └─ data: {"stage":"select_table", ...}
      data: {"kind":"answer","text":"厦门…"}
      event: done  {"buffered":true}
```

**关键决定**：`handle_chat` 是同步阻塞的（sqlite3 + requests）。写成
`async def` 里直接调它，一个 15s 查询就能让 42 个路由全部无响应——
`http.server` 的线程模型把这个坑盖住了，换 asyncio 就会暴露。

**当前状态**：本轮没有改 `handle_chat`（避免给旧服务引入回归）。所以默认
`PLATFORM_CHAT_BACKEND=legacy` 时，流里只有 `route` → `result` → `done`
三个事件；要看完整 7 段"思考过程"，用 `PLATFORM_CHAT_BACKEND=demo`。

要把默认后端也变成细粒度，给 `handle_chat` 加一个可选回调（6 行，不改变行为）：

```python
# platform_app/server.py
def handle_chat(sid, text, user=None, picked_db=None, on_stage=None):
    def stage(name, **info):
        if on_stage:
            on_stage(name, info)          # 回调里只做 push，不做 IO
    stage("route", label="判断意图")
    ...
    stage("select_table", label="BM25 选表", ms=5)
    stage("gen_sql", label="生成 SQL", ms=820)
    stage("execute", label="执行", ms=41)
```

`chat_service._legacy_turn()` 已经用 `inspect.signature` 探测
`on_stage` 是否存在：**没加也能跑（3 个事件），加了自动变细**。

## 四、四个必踩的坑

1. **422 会打断前端**。Pydantic 校验失败默认 422 + 原始错误数组，
   而 `index.html` 只认 400。`core/errors.py` 里已统一改回 400。

2. **`response_model` 会静默丢字段**。`handle_chat` 返回的字典字段随链路变化
   （`sql` / `rows` / `metric` / `learning_card`…），声明成严格模型后
   FastAPI 只输出声明过的字段，前端表现为"数据莫名其妙没了"。
   所以 `ChatOut` 用 `extra="allow"`，其余用 `Envelope` 透传。

3. **EventSource 发不了 POST**。`/api/chat/stream` 需要 body，只能用
   `fetch` + `ReadableStream` 读，且必须 `credentials:"same-origin"`，
   否则 HttpOnly Cookie 不带、直接 401：

   ```js
   const r = await fetch("/api/chat/stream", {
     method: "POST", credentials: "same-origin",
     headers: {"Content-Type": "application/json"},
     body: JSON.stringify({session_id: sid, text}),
   });
   const rd = r.body.getReader(), dec = new TextDecoder();
   let buf = "";
   for (;;) {
     const {value, done} = await rd.read();
     if (done) break;
     buf += dec.decode(value, {stream: true});
     for (const blk of buf.split("\n\n").slice(0, -1)) {
       const ev = /^event: (.+)$/m.exec(blk)?.[1] ?? "message";
       const data = JSON.parse(/^data: (.+)$/m.exec(blk)?.[1] ?? "{}");
       render(ev, data);            // stage / delta / result / done / error
     }
     buf = buf.slice(buf.lastIndexOf("\n\n") + 2);
   }
   ```

4. **`workers` 只能是 1**。`Gate` / `QueryCache` / `LoginThrottle` 都是
   进程内状态，4 个 worker 就有 4 份互不可见的闸门，乐观锁与幂等直接失效。
   要扩容，先把这三者落到 SQLite/Redis，再谈多进程。

> 附：FastAPI 0.16x 起 `include_router` 不再把子路由摊平进 `app.routes`
> （多了一层 `_IncludedRouter`）。写"路由自检"脚本要用 `app.openapi()["paths"]`，
> 否则会数出 0 条。

## 五、分五批上线（0~4，每批都可独立回滚）

| 批 | 内容 | 风险 | 回滚 |
|---|---|---|---|
| 0 | `core/` + `main.py` + 只读路由（health/role/stats/audit） | 极低 | 端口切回 8800 老服务 |
| 1 | 认证 + 会话 CRUD + `/api/chat`（非流式） | 中：Cookie | 同上 |
| 2 | `/api/chat/stream`（前端加开关，默认关） | 中：长连接 | 关开关 |
| 3 | 导入三件套（裸 body/multipart 双兼容，预览/提交复用旧实现） | 中：写库仍走 e2s | 前端上传分支回退 |
| 4 | 知识面写操作（promote/rebuild/approve，已落地） | 中：写共享知识库 | 只读降级 |

双跑对照：老 `server.py` 继续监听 8800，新服务用
`PLATFORM_PORT=8801` 启动；**对照期间把 SQLite 复制一份给新服务**，
不要两个进程写同一个文件（各自有连接与锁，WAL 只能兜读，不兜并发写）。
`/api/chat` 两端口各跑一遍，比对 `sql` 与 `rows` 必须逐字段相等——
**这才是"没改坏"的证据**。

## 六、验证

```bash
# 新服务默认端口是 8800，与旧服务相同；双跑必须显式改端口
PLATFORM_PORT=8801 \
PLATFORM_DATA_DIR=<复制出来的数据目录> \
PLATFORM_CHAT_BACKEND=demo \
python run.py                     # http://127.0.0.1:8801/api/docs

curl -N -X POST http://127.0.0.1:8801/api/chat/stream \
     -H "Content-Type: application/json" \
     -b "agent_sid=<token>" \
     -d '{"text":"每个城市的订单数","session_id":"s_x"}'

# 一键回归（stdlib，无 pytest/httpx 依赖；自动起临时服务并清理）
python scripts/smoke_test.py
```

`demo` 后端预期：`hello` → 7 个 `stage` → 若干 `delta` → `result`/`done`，
首字节 100ms 内出现（实测 12ms，总时长 1.68s）。
`legacy` 后端目前只有 `hello` → `route` → `result` → `done`，因为
`handle_chat` 还没有 `on_stage` 钩子（见 §3）。

## 七、本次缺陷修复记录（2026-11-23）

验收报告里的 P0/P1 已按 FIX-PLAN 修完，关键改动：

| 类别 | 修复 | 位置 |
|---|---|---|
| 鉴权 | 匿名 `stats/questions|failures|intents` → 401；`audit/writes` 补 audit 页；`DELETE /saved` 补 saved 页；ops 的 learning 不再被 router 级 kb 依赖挡死 | `admin.py` / `knowledge.py` |
| 契约 | `/api/pending` 恢复 `{"pending":[]}`；`/api/kb/patterns` 恢复 `{"items":[],"db":...}`；补 `POST /api/saved` | `chat.py` / `knowledge.py` / `admin.py` |
| 登录 | `/api/login/demo` 改传 `request.headers`（不再 dict 后丢 Host）；`/quick` 复用 `demo_host_ok` + 审计 | `auth.py` / `main.py` |
| 改密 | `PasswordIn` 接受 `confirm`；旧口令改为"传了才校验" | `schemas/auth.py` / `auth.py` |
| CSRF | 新增 `CSRFGuard`，复刻 `_cross_site`（Origin/Referer/Sec-Fetch-Site/Host） | `core/csrf.py` |
| 对话 | 失败轮次落 trace；自学习/纠错路由接回 `/api/chat`；demo 落消息+trace | `chat_service.py` |
| 六个端点 | `legacy_bridge` 无 socket 复用旧 Handler；导入/知识面不再 501 | `services/legacy_bridge.py` |
| 单例 | `deps.store/gate/cache/throttle` 统一复用旧服务实例，消除双 Store 分叉 | `api/deps.py` |
| 上传 | 裸 body + multipart 双兼容；补批次文件数/总大小；坏扩展名 400 不再 500 | `dataset.py` |
| 工程 | lifespan 替代 on_event；SSE 超时/取消；并发闸门改整数计数；requirements 补 fastapi/uvicorn/multipart | 多处 |

验证结果：

- `python scripts/smoke_test.py`：**37/37 通过**；
- `cd platform_fastapi && python -m unittest discover -s tests -v`：**8/8 通过**；
- `python run_all_tests.py`（旧服务 offline）：**46/46 通过**；
- SSE（demo）：首字节 12ms / 总 1.68s；
- 迁移后端点：**42 条全部有实现，无 501 / 405**。

仍保留的限制（已记录，不在本轮扩大改动）：

1. `handle_chat` 没有 `on_stage`，默认 legacy 的 SSE 只有粗粒度事件；
2. 客户端断开后 `handle_chat` 的工作线程杀不掉，只能等它自己结束
   （`cancel` 只停止入队，不中断同步调用）；
3. `BodyLimit` 只看 Content-Length，chunked 请求可绕过；
4. `legacy_bridge` 是过渡层，等旧 Handler 方法抽成
   `platform_app/services/*.py` 纯函数后删除；
5. `platform_fastapi/` 仍未提交（`git status` 为 `??`），上线前需要一次
   可回滚的 commit。
