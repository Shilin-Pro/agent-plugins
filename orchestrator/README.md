# orchestrator —— 主 LLM 调度器

> 用户说人话 → 主 LLM 看插件 manifest 决策 → 子进程执行插件 → 主 LLM 总结结果

## 架构

```
用户指令
   |
   v
+-------------------------------+
| hop1  主 LLM 决策              |  看 manifest 摘要（4 插件约 412 token，按插件数动态预算），不看表结构
|       tools = 4 个插件         |  决定：调谁 / 不调 / 参数怎么填
+-------------------------------+
   |
   v
+-------------------------------+
| 分发  子进程                    |  python -m plugins.<name>.cli run --stdin
|       stdout 只收一行 JSON      |  插件崩溃不影响主进程
+-------------------------------+
   |
   | ok=true          ok=false
   |    |                |
   |    |                v
   |    |        +------------------+
   |    |        | hop2 错误处置     |  error.code+hint 原样回传
   |    |        | 决定 retry/answer |  可改参数重试一次
   |    |        +------------------+
   |    v                |
+-------------------------------+
| hop2  主 LLM 总结              |  只拿 plugin.data，不重新生成 SQL
+-------------------------------+
   |
   v
  回答
```

**LLM 跳数恒为 1 或 2**：决策 1 次；需要总结时再 1 次。重试路径用本地兜底总结，不引入第 3 次调用。

## 文件

| 文件 | 职责 |
|---|---|
| `registry.py` | 扫描 `plugins/*/manifest.json`，坏 manifest 跳过并记录 problems |
| `router.py` | manifest → OpenAI tools（分级瘦身）+ 决策 + 总结；function calling 不可用时降级 JSON |
| `dispatch.py` | 子进程调度、信封解析、超时与崩溃兜底 |
| `main.py` | 端到端入口、时序 Trace、CLI |
| `tokens.py` | token 估算（预算控制用） |

## 用法

```powershell
$env:PYTHONIOENCODING="utf-8"
$PY = "E:\dify实战\excel2mysql\.venv\Scripts\python.exe"
cd E:\dify实战\agent-plugins

# 只看插件发现 + tools 预算，不调 LLM
& $PY -m orchestrator.main --check

# 单次
& $PY -m orchestrator.main --query "每个城市有多少订单"

# 交互
& $PY -m orchestrator.main --interactive

# 输出完整轨迹 JSON
& $PY -m orchestrator.main --query "..." --json
```

## 实测数字（本机）

### tools 预算

> 2026-11-21 更新：插件已从 2 个增加到 4 个（e2s/nl2s/dml/kb）。
> 预算改为「300 基础 + 每多 1 个插件 60」，4 插件 = 420 token；
> 实测 `--check` 见 `tools_info`（tier / est_tokens / within_budget）。

| 项 | 值 |
|---|---|
| 插件数 | 4（e2s / nl2s / dml / kb）|
| tools token | 实测见 `python -m orchestrator.main --check`（4 插件约 400 上下，预算 420）|
| 瘦身档位 | 超预算时逐档瘦身（full → no_not → short_when → params_only → name_only）|
| 决策 prompt | 约 750 token（含 tools）|

### 三条端到端（实测）

| 指令 | 决策 | 跳数 | 总耗时 |
|---|---|---|---|
| 每个城市的订单数 | function_call → nl2s | 2 | 15.7s |
| 看看 case1.xlsx 的结构 | function_call → e2s（**参数错→自动重试成功**）| 2 | 8.9s |
| 你好，你能做什么 | answer（不调插件）| 1 | 5.4s |

### 各跳耗时构成（查数链路）

```
registry scan      6ms   发现 4 个插件
tools build        0ms   约 400 token / 预算 420（4 插件）
决策 hop1       3684ms   function_call → nl2s（模型 2848ms）
分发 nl2s       8751ms   subprocess，退出码 0
总结 hop2       3254ms   plugin.data → 回答
总耗时         15696ms   LLM 跳数 = 2
```

## 自动重试（实测有效）

模型把 `mode` 填成 `read_only`（合法值只有 `inspect`/`import`）：

```
决策 hop1    function_call → e2s  参数 {"mode": "read_only"}
分发 e2s     退出码 2 (BAD_PARAMS)
失败处置      模型看懂错误，改参重试
重试 e2s     退出码 0，成功
```

参数校验 + 错误回传 + 单次重试，全程 2 跳。

## function calling

优先原生 `tools` + `tool_choice=auto`。
服务端返回不支持时（HTTP 400/422）自动降级为「让模型输出 JSON 决策」，并把结果记在 `decision.hop`：

| hop 值 | 含义 |
|---|---|
| `function_call` | 原生工具调用可用 |
| `json` | 降级 JSON 决策 |
| `none` | 未调插件，直接答 |

**本机实测：DeepSeek V4.1 Flash（deepseek-flash） 原生 function calling 可用**，未触发降级。

## 约束

- orchestrator 内**不含任何表名、字段名、业务规则**
- 只读 manifest，不读插件源码
- 插件崩溃/超时不影响主进程
- 一次规划 LLM 跳数 <= 2