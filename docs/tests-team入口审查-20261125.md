# tests/team「直连 8800」性质审查（2026-11-25 · 切片 C，只审不改）

> 起因：阶段 4.4 拍板"FastAPI 是唯一对外入口"，遗留事项写的是"tests/team 里
> 直连 8800 的用例未迁"。本审查先弄清"直连"到底是什么性质，再决定迁不迁。
> 结论先行：**没有任何用例连 8800 端口——"直连 8800"是文档措辞失真**；
> 真实性质是「4 个套件在进程内直接实例化**旧版 http.server 栈**跑 HTTP 语义测试」。

## 1. 事实清单（全部核实过）

| 套件 | 实例化方式 | 端口 | 测什么 |
|---|---|---|---|
| `tests/team/test_import_upload.py:62` | `server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler)` | **0（随机）** | Excel 上传→preview→commit 全链路（真 MySQL，160s） |
| `tests/team/test_login_simple.py:33` | 同上 | 0 | 登录简化、Cookie、登录节流 |
| `tests/team/test_platform_p0_fixes.py:47` | 同上 | 0 | 平台 P0 修复回归（17 例） |
| `tests/team/test_platform_smoke.py:46` | 同上 | 0 | 平台冒烟与知识库问答（10 例） |
| `tests/team/test_gateway_contract.py:67` | 自建 `_FakeBackend` 的 ThreadingHTTPServer | 0 | LLM 网关契约（假后端，与平台入口无关） |
| 其余 9 个 team 套件 | 不起 HTTP（store/GATE/CACHE 组件级） | — | 确认终态、模板闸门、循环闸门、缓存、台账、知识库 |

关于"8800"字样：全 tests/team 只有一处——`test_import_upload.py:359` 的**注释**
（"真实浏览器带 `Origin: http://127.0.0.1:8800`，必须与 Host 完全一致才算同源"），
是解释同源校验规则的说明文字，不是连接目标。8800 是旧版
`python -m platform_app.server` 的默认端口（阶段 4.4 已标注"仅测试用"）。

## 2. 性质判定

1. **不是"连活服务"**：4 个套件都是 `setUpClass` 里进程内起服务、`tearDownClass`
   关闭，随机端口，不依赖也不验证任何"跑在 8800 的服务"。冒烟跑挂了不影响它们，
   反之亦然。
2. **但它们验证的是旧传输层**：`server.Handler` 是 11600 行 http.server 的路由/
   鉴权/同源逻辑（现已冻结为内部库）。这 4 个套件是**旧 Handler 的 HTTP 语义回归**，
   绿了不代表 FastAPI 入口对；FastAPI 的对应路由走了 `legacy_bridge` 适配层，
   两边契约靠人肉保持一致。
3. **同源校验被测了两遍**：旧栈版在 `test_import_upload.py:359`（Origin==Host），
   FastAPI 版在 `platform_fastapi/scripts/smoke_test.py:194-201`（evil Origin 拒、
   同源收）。同一契约两处实现，漂移风险实锤——这正是"入口单一化"要消灭的。

## 3. 与 FastAPI 冒烟的重叠分析

`platform_fastapi/scripts/smoke_test.py`（48 项 check）已覆盖：demo 登录、health、
多角色 401/403 矩阵、`/api/pending` 与 `/api/kb/patterns` 契约键、`/api/saved` CRUD、
Origin 反 CSRF、import preview/commit 坏批次 400、chat 主链路。

| 旧栈 4 套件独有的覆盖 | 说明 |
|---|---|
| 真实 multipart 文件上传 + 真库建表（test_import_upload，160s） | 冒烟只有"坏批次=400"，没有真文件全链路 |
| 登录节流细节（test_login_simple） | 冒烟只测登录成功/403，未测连错锁 |
| P0 修复的 HTTP 层断言（test_platform_p0_fixes 17 例） | 部分与冒烟重叠，部分（审计操作人/KB 权限收口细节）独有 |
| 平台冒烟的会话/知识库问答细节（test_platform_smoke 10 例） | 与冒烟重叠度最高，迁移成本最低 |

## 4. 迁移决策建议（供下一轮拍板，本轮不动手）

| 选项 | 内容 | 代价 | 收益 |
|---|---|---|---|
| A. 全迁 | 4 套件改 FastAPI TestClient（import 真上传走 `legacy_bridge`） | 大（真上传/节流断言要重写夹具） | 旧栈 HTTP 测试清零，入口单一化彻底落地 |
| B. 分级迁（推荐） | 先迁重叠度最高的 `test_platform_smoke`（删旧版重复断言，保留冒烟独有的）；`test_import_upload` 的"真上传全链路"改造成 FastAPI TestClient 版**新增**而非替换（旧版保留至 FastAPI 版跑稳一轮）；`test_login_simple`/`test_platform_p0_fixes` 排后 | 中 | 消灭最危险的契约双写，真上传回归零损失 |
| C. 不迁，钉住现状 | 在两套件头部注释声明"本套件验证的是冻结旧栈，唯一对外契约以 smoke_test 为准" | 极小 | 诚实但双写漂移风险长存 |

**迁移前置条件**：`legacy_bridge` 的 import preview/commit 必须先有纯函数化拆分
（迁移台账里的遗留项）——否则 TestClient 版只是把"直连旧栈"换成"直连桥"，性质没变。

## 5. 一句话结论

"直连 8800"不存在；真实问题是**旧传输层与 FastAPI 各自维护同一批 HTTP 契约断言**。
建议按选项 B 分级迁移，且先把 legacy_bridge 拆纯函数，再动测试。
