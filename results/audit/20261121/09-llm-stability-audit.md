# 09 · LLM 稳定性审计：思考模式 / temperature / seed（2026-11-21 晚）

> 用户问：LLM 层大模型是否都关闭了思考模式、把温度和 seed 调稳了？
> 结论：**是**（当前生效配置 + 线上实测都确认），但审计发现并修复了一个
> 「orchestrator 走第三方网关时 temperature 仍为 0.7」的漂移点。

---

## 一、网络层只有两个入口，没有旁路

全项目文本 LLM 调用最终只经过两处真实 HTTP 请求构造：

| 入口 | 使用方 |
|---|---|
| `excel2mysql._call_llm` → `llm_payload()` | excel2mysql/webapp、e2s catalog、nl2s（生成/修复/空结果/新审稿）、orchestrator `llm.text`、platform 学习（经 ollm） |
| `orchestrator.llm.chat` → `build_payload()` | 工具决策（function calling）、agent_loop、router 的第二跳、学习 agent |

其它地方（`plugins/nl2s/db.call_llm`、`platform_app`、`plugins/e2s/catalog` 等）
都只是转调这两个入口，没有再自己拼请求体。回归里加了调用点断言：
`nl2s.db.call_llm` 与 `orchestrator.llm.text` 必须落到 `core._call_llm`。

## 二、当前生效配置（真实读取）

```
api_base            https://api.deepseek.com
model               deepseek-flash
deterministic       True            # LLM_DETERMINISTIC 默认 1
temperature         0.7 (配置值)    # deterministic=True 时实际发送 0
seed                42 (配置值)     # 只有第三方网关会真正发
enable_thinking     False           # 环境变量.txt: LLM_ENABLE_THINKING=0
```

## 三、按供应商分流后的实际请求体

| 端点 | 思考模式 | temperature | seed / top_k |
|---|---|---|---|
| DeepSeek 官方（含 `/v1` 别名） | `thinking: {"type":"disabled"}` | **0**（确定性模式） | **不发**（官方无 seed/top_k；presence/frequency 已废弃，也不发） |
| 第三方 OpenAI 兼容网关 | `enable_thinking: false` | **0** | `seed=42`、`top_p=1`、`top_k=1`、`n=1`；服务端 400/422 拒绝时自动去掉 seed/top_k 重试 |
| 开启思考（`LLM_ENABLE_THINKING=1`） | 官方 `thinking.type=enabled` + `reasoning_effort` | 不发（官方文档：思考模式 temperature 不生效） | 不发 |

**DeepSeek 官方没有 `seed` 参数**，所以"固定 seed"在官方端点做不到；
当前稳定性依赖：关闭思考 + `temperature=0`（贪婪解码）。若要 seed 级复现，
需自建/网关端点（代码已支持，自动带 seed=42）。

## 四、线上实测（2026-11-21，真实 DeepSeek 官方）

用当前 `llm_payload` 直接请求，检查返回头里的思考痕迹：

```
A 当前配置（thinking=disabled, temp=0）
   → content 正常，reasoning_content 长度 = 0
   → usage 只有 prompt/completion tokens，无 reasoning tokens
   → finish_reason = stop
同一 payload 连发两次
   → 两次 completion_tokens 相同、内容长度相同（高度稳定）
```

## 五、审计发现并修复的漏点

`orchestrator/llm.py` 的网关分支此前：

```python
p["temperature"] = temp                 # 0.7
if c["deterministic"]:
    p.update({... "seed": ...})         # 忘了覆盖 temperature
```

→ 配了确定性，但走网关时仍在 0.7 采样（core 侧一直是 0，两边漂移）。
已改为 `p["temperature"] = 0 if deterministic else temp`，并补回归：

- `orchestrator.tests.test_llm_payload`：
  `test_gateway_keeps_legacy_params` 增加 `temperature == 0` 断言；
  新增 deterministic 关闭时 temp=0.7 的两条用例。
- 新增 `tests/unit/test_llm_payload_core.py`：core 侧官方/网关 ×
  确定性开关 × 思考开关全矩阵；官方不得带 seed/top_k/enable_thinking；
  并断言 nl2s、orchestrator 文本调用都路由到 core。

## 六、如何调整

| 想做什么 | 配置 |
|---|---|
| 需要模型推理（慢、且不接受温度控制） | `LLM_ENABLE_THINKING=1` |
| 明确要随机性/创意 | `LLM_DETERMINISTIC=0` + `LLM_TEMPERATURE=0.7` |
| 网关固定 seed | `LLM_SEED=42`（默认已是 42，仅网关生效） |
| 换模型/端点 | `LLM_MODEL` / `LLM_API_BASE`；官方与网关参数会自动分流 |

注意：即使 temperature=0，云端 API 仍可能因负载均衡/浮点累加顺序/模型悄悄升级
产生极小差异，这是云端服务的边界，不是配置没生效。

## 七、验证

- 新增/修改 payload 回归 **18 条全过**；
- 全量回归：`results/test_report_llm_stability.json`（本次运行 50 套件）。
