# -*- coding: utf-8 -*-
"""评测器自身的正确性：结果比对不能把"对的判错"或"错的判对"。

为什么值得单独测
----------------
`eval_nl2s_accuracy` 是质量门禁，它自己错了比没有门禁更糟：
- 判太松 -> 用错字段的 SQL 也能过，门禁变成橡皮章；
- 判太严 -> 等价写法被判错，天天误报，最后没人看它。

本文件只测纯函数，不连库不调模型，秒级可跑。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__))))))

from plugins.nl2s.tests.eval_nl2s_accuracy import _compare  # noqa: E402

CASES = []


def check(name, gold_rows, gold_cols, got_rows, got_cols, mode, want_value):
    shape_ok, value_ok, note = _compare(gold_rows, gold_cols, got_rows, got_cols, mode)
    CASES.append((name, value_ok == want_value, "value=%s note=%s" % (value_ok, note)))


def main():
    g = [{"pay_channel": "alipay", "cnt": 8}, {"pay_channel": "wechat", "cnt": 8}]
    gc = ["pay_channel", "cnt"]

    check("同结果", g, gc, g, gc, "set", True)
    check("行序无关", g, gc, list(reversed(g)), gc, "set", True)
    check("列序无关",
          g, gc,
          [{"cnt": 8, "pay_channel": "alipay"}, {"cnt": 8, "pay_channel": "wechat"}],
          ["cnt", "pay_channel"], "set", True)
    check("ROUND 位数不同算对",
          g, gc,
          [{"pay_channel": "alipay", "cnt": 8.004}, {"pay_channel": "wechat", "cnt": 8}],
          gc, "set", True)
    check("真差异必须判错",
          g, gc,
          [{"pay_channel": "alipay", "cnt": 8.02}, {"pay_channel": "wechat", "cnt": 8}],
          gc, "set", False)
    check("少一行判错", g, gc, g[:1], gc, "set", False)
    check("多带列判错（多行）",
          g, gc,
          [{"pay_channel": "alipay", "cnt": 8, "x": 1},
           {"pay_channel": "wechat", "cnt": 8, "x": 1}],
          ["pay_channel", "cnt", "x"], "set", False)
    check("重复行不能被 set 吞掉",
          [{"a": "x"}, {"a": "x"}], ["a"], [{"a": "x"}], ["a"], "set", False)

    # top 模式：只比首行，且允许模型多带列
    t = [{"order_id": 3009}]
    tc = ["order_id"]
    check("top 只比首行", t, tc, [{"order_id": 3009}, {"order_id": 1}], tc, "top", True)
    check("top 多带列算对",
          t, tc, [{"order_id": 3009, "receive_time": "2026-01-05"}],
          ["order_id", "receive_time"], "top", True)
    check("top 值错判错", t, tc, [{"order_id": 3010}], tc, "top", False)
    check("top 少列判错", t, tc, [{"receive_time": "x"}], ["receive_time"], "top", False)

    # 数值边界：整数 ID 不能被"相对容差"放过（历史 bug）
    check("ID 相差 1 判错", [{"v": 3009}], ["v"], [{"v": 3010}], ["v"], "set", False)
    check("金额差 1 分判错",
          [{"v": 1234.56}], ["v"], [{"v": 1234.57}], ["v"], "set", False)
    check("4 与 4.00 算同值", [{"v": 4}], ["v"], [{"v": 4.0}], ["v"], "set", True)
    check("空对空算对", [], [], [], [], "set", True)

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-30s %s" % ("OK" if ok else "FAIL", name, detail))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
