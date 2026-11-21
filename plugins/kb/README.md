# kb：企业知识库插件（v1.0.0）

自包含的文档知识库：导入 md/txt/csv → 父子分段 → **纯本地 Ollama 向量化** → 混合检索（向量 + 关键词）→ 带引用溯源的命中。文档内容**绝不出内网**。

## 三个模式

| mode | 作用 | 闸门 |
|---|---|---|
| `search` | 检索：问题 → Top-k 父段 + 引用（`kb:doc:chunk`） | 免确认 |
| `ingest` | 导入：文件/目录 → 切分 → 向量化 → 入库 | **必须人工确认** |
| `status` | 统计：文档数/分块数/已向量化数/文档清单 | 免确认 |

## AI 调度

`orchestrator.registry.discover()` 自动发现本插件（已验证：`['dml','e2s','kb','nl2s']`），hop1 决策的 tools 里自动出现 kb——「报销流程是什么」→ kb，「销售额多少」→ nl2s，**调度零硬编码**。

RBAC：kb 已注册为四类角色的**只读检索**能力；导入文档会写库，仍走 Gate 人工确认。
平台前置路由 `_try_kb_direct` 与正常调度一样校验 `can_use_plugin`，不会成为权限旁路。

## 关键设计

- **纯本地**：向量化只指向 `KB_OLLAMA_BASE`（默认 `http://127.0.0.1:11434`）+ `KB_EMBED_MODEL`（默认 `bge-m3`，需 `ollama pull bge-m3`）。Ollama 不可用时 ingest 直接拒绝（绝不静默导入没有向量的文档）；search 在无向量数据时退化为纯关键词（不出网）。
- **父子分段**（`chunker.py`，借鉴 Dify 实验台验证的"切分 > rerank"结论）：子段 ≤300 字用于匹配，父段 ≤1200 字喂 LLM；md 按标题分节、csv 每行子段自带表头。
- **混合打分**（`retriever.py`）：`0.7×向量余弦 + 0.3×关键词命中`；无向量退纯关键词；同父段取最优子段归并。
- **幂等导入**：内容 sha256 相同自动跳过；越界路径拒绝（默认只收 `data/uploads`，`KB_ALLOWED_ROOTS` 可放开）；单文件 ≤10MB、单次 ≤20 文件 / ≤400 分块（`KB_MAX_*` 可调）。
- **自包含存储**：`data/kb/kb.sqlite`（插件自持，不反向依赖平台层）；embedding 存 float32 BLOB，numpy 余弦。

## 配置项（环境变量 / agent-plugins/.env）

| 变量 | 默认 | 说明 |
|---|---|---|
| `KB_OLLAMA_BASE` | http://127.0.0.1:11434 | 本机 Ollama 地址 |
| `KB_EMBED_MODEL` | bge-m3 | 向量模型 |
| `KB_EMBED_TIMEOUT` | 60 | 单请求超时（秒） |
| `KB_DB_PATH` | data/kb/kb.sqlite | 知识库 SQLite 路径 |
| `KB_ALLOWED_ROOTS` | data/uploads | 允许导入的根目录（分号分隔） |
| `KB_MAX_FILES` / `KB_MAX_FILE_MB` / `KB_MAX_CHUNKS` | 20 / 10 / 400 | 导入限额 |

## 测试

`python -m plugins.kb.tests.selftest_kb`（23 条，offline：切分/存储/检索/契约，注入 fake embedder 全离线；已注册进 `run_all_tests.py`）。

## 真实验证（2026-11-19）

`员工差旅报销制度.md` 导入（5 块 / 621ms / 真 bge-m3），四问法全命中正确小节（含"住酒店有上限吗"这类无字面重叠的同义改写），每条带 `kb:doc:chunk` 引用。

## 二期候选

pdf/docx 解析（pypdf/python-docx）、平台 KB 页管理界面、引用在 hop2 总结里的强制回带、检索评测集（沿用 rag-dify-optimization 方法论）。
