# 统一 API 网关（Web 与桌面软件通用）

在现有两个 HTTP 服务前面加一层**统一入口**，后端代码一行不改。Web 前端和桌面软件只连这一个端口，用同一套接口、同一种响应格式、同一套鉴权模型。

```
                        ┌─────────────────┐
   Web 浏览器 ──Cookie──▶│                 │
   桌面软件 ──API Key───▶│  统一网关 :8900  │──▶ platform_app :8800
   事件源/IoT ─API Key──▶│  /api/v1/...    │──▶ stock-flow    :8801
                        └─────────────────┘
```

## 为什么这样做就能"通用"

| 维度 | 之前（两套服务） | 现在（一套网关） |
|---|---|---|
| 入口 | 8800 和 8801 两个端口、两套路径 | 只有一个 8900，统一 `/api/v1/` 前缀 |
| 响应格式 | 各返回各的 | 统一信封 `{code,message,data,trace_id,ts}` |
| 鉴权 | 平台有会话、事件服务裸奔 | Web 用 Cookie、软件/设备用 API Key，网关统一收口 |
| 错误 | HTTP 状态码各定义 | 统一错误码（0 成功 / 4xxxx 客户端 / 5xxxx 服务端） |
| 文档 | 无 | OpenAPI 3.0 契约，可一键生成各语言 SDK |
| 跨域 | 未处理 | OPTIONS 预检 + CORS 白名单 |

关键点：**通用性不来自"把函数包成接口"，而来自统一契约**。有了 OpenAPI 文档，Web、桌面、Java 后端都能各自生成客户端，谁都不用猜字段。

## 目录结构

```
api-gateway/
├── gateway.py           网关服务（标准库，零第三方依赖）
├── config.json          API Key→用户映射、后端地址、CORS 白名单
├── openapi.json         OpenAPI 3.0 契约（32 个接口）
├── sdk/
│   ├── client.py        Python SDK（桌面软件/脚本/服务端）
│   ├── client.js        JavaScript SDK（Web/Electron/Node）
│   └── test_e2e.py      端到端验证（20 项）
└── README.md
```

## 启动（三步）

先确保 MySQL 和 LLM 配置就绪，然后开三个终端：

```bash
# 1. 平台后端（项目根目录）
cd E:/dify实战/agent-plugins
python -m platform_app.server                 # 默认 :8800

# 2. 商品流转后端
cd E:/dify实战/agent-plugins/stock-flow/src
python receiver.py --port 8801

# 3. 统一网关
cd E:/dify实战/agent-plugins/api-gateway
python gateway.py                             # 默认 :8900
```

验证：`curl http://127.0.0.1:8900/api/v1/health`，两个后端都 `up:true` 即就绪。
接口契约：`curl http://127.0.0.1:8900/api/v1/openapi.json`。

## 两种调用方式

### Web 前端（会话 Cookie）

先登录拿到 `HttpOnly` Cookie，之后浏览器自动携带，SDK 里不必手动传 Key：

```javascript
import { GatewayClient } from './client.js';
const api = new GatewayClient();            // 不传 apiKey，走 Cookie
await api.request('POST', '/api/v1/platform/api/login', {
  body: { user_id: 'u_analyst', password: '<口令>' }, apiKey: false
});
const data = await api.chat('上个月各城市的订单数');
```

### 桌面软件 / 脚本（API Key）

```python
from client import GatewayClient
api = GatewayClient(api_key='dw_analyst_2026_demo')
print(api.chat('上个月各城市的订单数'))
api.push_event({
    'event_id': 'WMS-20261119-0001',
    'event_type': 'product_received',
    'event_time': '2026-11-19 15:30:00',
    'source': 'wms',
    'payload': {'product_id': 3021, 'qty': 20, 'warehouse': '深圳仓'}
})
```

**API Key 怎么变成合法身份**：网关校验 Key → 查到配置里的 `user_id` → 调用 `Store.create_web_session()` 建一个服务端会话 → 注入 `agent_sid` Cookie 转发。后端看到的是普通登录会话，RBAC 照常生效。所以：

- 前端**无法**通过请求体伪造角色（网关和后端都不认 body 里的 user_id）
- 换 Key 就等于换身份，权限由后端按角色下发，网关不放行任何越权请求

## 统一响应信封

```json
{
  "code": 0,
  "message": "ok",
  "data": { "...": "后端原始响应，结构随接口不同" },
  "trace_id": "a1b2c3d4e5f60718",
  "ts": 1760000000000
}
```

错误码：`0` 成功；`40001` 参数错、`40101` 未认证、`40301` 无权限、`40401` 不存在、`40901` 冲突、`41301` 请求过大、`42901` 限流；`50001` 内部错误、`50201` 后端不可用、`50401` 超时。

`trace_id` 每请求一个，同时出现在响应头 `X-Trace-Id` 和信封里。报障时带上它能在网关和服务日志里对上。

## 接口清单（节选）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/health` | 聚合健康检查（免鉴权） |
| GET | `/api/v1/openapi.json` | 接口契约（免鉴权） |
| POST | `/api/v1/platform/api/login` | 登录（免鉴权） |
| GET | `/api/v1/platform/api/role` | 当前身份与权限 |
| POST | `/api/v1/platform/api/chat` | 自然语言查数 / 写操作 |
| GET | `/api/v1/platform/api/pending` | 待确认写操作 |
| POST | `/api/v1/platform/api/confirm/{pid}` | 确认执行写操作 |
| GET | `/api/v1/platform/api/stats/summary` | 用量统计 |
| GET | `/api/v1/platform/api/kb/lookup` | 知识库查询 |
| POST | `/api/v1/stock/events` | 商品状态事件入库（**强制 API Key**） |
| GET | `/api/v1/stock/stats` | 事件成功率 |
| POST | `/api/v1/stock/replay` | 重放失败事件 |

完整 32 个接口见 `openapi.json`。网关同时兼容 `/api/v1/platform/role` 和 `/api/v1/platform/api/role` 两种写法。

## 验证结果

| 项目 | 结果 |
|---|---|
| 网关端到端（`sdk/test_e2e.py`） | **20/20 通过**：鉴权、信封、trace、查数、事件幂等、非法流转、监控、RBAC |
| 项目全量回归 | **17/17 通过**，零破坏 |
| 聚合健康 | 两个后端均 `up:true` |
| 处理耗时 | 事件入库 p95 = 8ms |

## 安全边界（重要）

1. **API Key 是明文配置，演示级**。生产必须移到环境变量或密钥管理服务，并全程 HTTPS。
2. **网关只绑 `127.0.0.1`**。要外网访问请在前面挂 Nginx + TLS，不要直接暴露。
3. **浏览器端不要写死 API Key**。生产应由后端下发短期票据；演示或 Electron/Tauri 套壳内使用可接受。
4. **权限仍由后端 RBAC 判定**，网关只负责身份传递，不做越权放行。
5. 登录限速、CSRF 同源校验、SQL 安全校验等原有防护全部保留在后端，网关没有绕过它们。

## 后续接真实桌面/企业系统

- **Python 桌面软件（PyQt/Tkinter）**：直接用 `sdk/client.py`，零改造。
- **Electron/Tauri**：用 `sdk/client.js`，API Key 放主进程，渲染进程通过 IPC 调用。
- **Java/企业系统**：拿 `openapi.json` 用 OpenAPI Generator 生成 Java 客户端。
- **公网部署**：Nginx 反代 8900 + TLS + 域名白名单；API Key 换成 OAuth2/SSO 签发的短期 Token。
