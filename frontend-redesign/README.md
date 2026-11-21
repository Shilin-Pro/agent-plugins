# frontend-redesign（设计稿，不参与运行）

这个目录是平台前端的**重设计稿/备份**，没有任何运行入口引用：

- 真正生效的前端是 `platform_app/index.html`（由 `server.py` 的 `_load_index()` 读取）。
- 本目录的 `index.html` 只用于对比设计，**不要在这里改线上行为**。
- 两者字段/接口可能漂移；改前端请改 `platform_app/index.html`，并用
  `tests/team/test_platform_*.py` 回归。

处置建议：归档到 `archive/frontend-redesign/` 或删除（2026-11-21 验收建议，待产品确认）。
