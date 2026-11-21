# -*- coding: utf-8 -*-
"""kbcore：kb 插件的三个纯模块（切分 / 向量化 / 检索）+ 自带存储。

分层纪律：
  - chunker / retriever / kbstore：纯本地，绝不发网络请求（可离线测试）；
  - embedder：唯一发 HTTP 的模块（只指向本机 Ollama，文档不出内网）。
"""
