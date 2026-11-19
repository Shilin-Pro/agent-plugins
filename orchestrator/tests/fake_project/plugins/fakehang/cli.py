# -*- coding: utf-8 -*-
"""假挂死插件：用于验证 dispatch 的 timeout 路径。"""
import sys
import time

if __name__ == "__main__":
    sys.stderr.write("fakehang: sleeping\n")
    time.sleep(60)
    print('{"ok": true, "data": {}}')
