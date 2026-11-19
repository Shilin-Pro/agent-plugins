# -*- coding: utf-8 -*-
"""假崩溃插件：模拟"插件正在被另一个 agent 写、语法/依赖坏了"的情况。"""
raise RuntimeError("fakecrash: boom at import time")
