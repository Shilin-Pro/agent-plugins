# 红测记录（修复前）

> 目的：证明新增验收用例不是「照着修复写」的——它们在未修复代码上真实失败。
> 记录时间：2026-11-19 16:37（修复前）
> 运行方式：`python -m tests.team.<module>`（项目 venv）

## 汇总

| 模块 | 结果 | 关键失败 |
|---|---|---|
| `test_platform_smoke` | FAILED (failures=1, errors=1) | KB 问答 HTTP 500；`configured_password_matches` 不存在 |
| `test_kb_rbac` | FAILED (failures=1, errors=1) | boss 插件清单无 kb；直通路径 `AttributeError` |
| `test_kb_confirm` | FAILED (failures=1) | 确认回复「已执行 kb，影响 None 行」 |
| `test_gateway_contract` | FAILED (failures=3) | 登录 401、users 401、CORS 断言未到达 |
| `test_stock_flow_api` | FAILED (failures=4) | 坏事件 503、重放后死信仍在 |

## 关键原始断言

### BUG-002 / BUG-009（平台）

```
[500] POST /api/chat err_id=...
  File ".../platform_app/server.py", line 572, in handle_chat
    r = _try_kb_direct(sid, text, user, t0)
  File ".../platform_app/server.py", line 213, in _try_kb_direct
    STORE.log_usage((user or {}).get("id"), sid, "kb", "kb:direct", ...)
  File ".../platform_app/store.py", line 516, in log_usage
    (user.get("id"), user.get("dept"), user.get("role"), ...)
AttributeError: 'str' object has no attribute 'get'
```

```
AssertionError: 500 != 200 : {'ok': False, 'error': '服务内部错误', 'err_id': '...'}
```

```
ERROR: test_configured_password_drift_is_detectable
AttributeError: 'Store' object has no attribute 'configured_password_matches'
```

### BUG-003（知识库权限）

```
AssertionError: 'kb' not found in ['e2s', 'nl2s', 'dml'] : 角色 boss 的插件清单缺少 kb
ERROR: test_direct_path_honours_plugin_permission ... AttributeError: 'str' object has no attribute 'get'
```

### BUG-008（确认卡片）

```
AssertionError: '文档' not found in '已执行 `kb`，影响 **None** 行。 ... "task": null, "affected": null ...'
```

### BUG-004 / BUG-005（网关）

```
POST /api/v1/platform/api/login -> 401
{"code": 40101, "message": "login required or provide X-API-Key"}

GET /api/v1/platform/api/users -> 401
AssertionError: 401 != 200
```

CORS 直接探测（修复前）：

```
GET /api/v1/platform/api/users (Origin: http://127.0.0.1:5173)
Access-Control-Allow-Origin: *
Access-Control-Allow-Credentials: true
```

### BUG-006 / BUG-007（库存事件）

```
POST /events（缺 event_time） -> 503 internal_error "缺少字段: event_time"
POST /events（未知类型）      -> 503 internal_error "未知 event_type: product_exploded"
POST /events（qty="abc"）    -> 503 internal_error "invalid literal for int()..."
AssertionError: 503 != 400
```

```
重放成功后仍留在死信队列
AssertionError: 'TEAM-sell-...' unexpectedly found in [...]
```

## 修复后

见 `results/team_green_after_fix.txt`：5 个模块 19 条用例全部 OK；全量回归 20/20。
