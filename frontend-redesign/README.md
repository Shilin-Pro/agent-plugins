# frontend-redesign（设计稿与版本备份，不参与运行）

这个目录存放平台前端的**历史版本与设计稿**，没有任何运行入口引用：

- 真正生效的前端是 `platform_app/index.html`（由 `platform_app/server.py` 的
  `_load_index()` 与 `platform_fastapi` 的 `SETTINGS.index_html` 共同读取）。
- `index-v1-backup-20261124.html` 是 2026-11-24 重设计前的 v1 完整备份
  （浅色 Swiss 风格版），需要回退时直接复制回 `platform_app/index.html` 即可。
- `index.html` 是 2026-11-19 的前端演示稿（静态 demo，接口字段已与现行版本漂移）。

## v2（2026-11-24 重设计）要点

- 视觉：Modern tool / Builder SaaS（Linear·Vercel 系），深空蓝黑暗色优先 +
  明暗双主题（侧栏底部月亮按钮切换，localStorage 记忆）。
- 新接服务（v1 有后端没前端入口）：
  1. `POST /api/chat/stream` — SSE 流式问答（阶段步骤条 + SQL/答案增量打字流）；
     旧后端 404 时自动回退 `POST /api/chat`。
  2. `GET /api/sessions/<sid>/traces` — 运行轨迹抽屉（顶栏波形图标）。
  3. `GET /api/stats/failures` + `/api/stats/intents` — 数据看板「失败分类」「意图热点」。
  4. `GET /api/kb/lookup` — 知识库页「命中测试」。
  5. `GET /api/learning/changes` — 知识治理第 4 个 tab「变更流水」。
- 操作性：Ctrl/⌘+K 命令面板（切页/搜会话/切库/示例）、`/` 聚焦输入、
  会话按「今天/7天内/更早」分组、统一骨架屏与空状态。
- 业务契约（API、字段、函数名）与 v1 保持一致；`tests/team/test_platform_*.py` 仍适用。
