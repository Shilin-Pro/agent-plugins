# -*- coding: utf-8 -*-
"""反射控制器：收齐各道检查的信号，统一决定"下一步做什么"。

## 为什么需要（2026-11-24）

链路上原本有六道检查，各自为政：

    sql_review   审静态结构（漏时间/排名/分组）→ 自己重生成 1 次
    guard/列名   审表列是否存在 → 自己 repair 1 次
    repair_sql   SQL 跑不起来 → 改一次
    empty_repair 0 行 / 丢过滤 → 改字面量或**断言 genuine_empty**
    verify       结果可不可信 → 判完就把结论写进 data，不驱动任何动作
    replan       我加的，但触发条件是硬编码的 if

三个后果（都是实测踩到的）：

1. **同一件事两个相反结论**。「家用电器有哪些」同时得到
   `empty_repair: genuine_empty`（空是真没有数据）和
   `verify: STRUCTURALLY_EMPTY`（不是没数据）。前者先算出来、先被上层信，
   于是用户看到「共 0 行」。
2. **审稿不知道执行结果**。`sql_review` 确认"时间/排名/分组都有"就通过，
   至于跑出来是不是空的，那个信息在它后面两步才产生。
3. **两条重试路径互不知情**。`repair`（改语法）和 `replan`（改进法）
   可能朝同一方向各烧一次 LLM。

## 本模块的定位

**只做仲裁，不重复实现任何检查。** 输入全是现成的信号，零新增开销；
输出是一个动作。这样"谁说了算"被收进一个可测的纯函数里，
而不是散落在 plugin.py 的 if 里。

## 信号可信度（冲突时的排序）

    实证 > 事实 > 启发式

    verify（实查过取值）      > exec（SQL 真跑了） > sql_review（正则猜的）
    > empty_repair（推理得出的断言）

`empty_repair.genuine_empty` 的推理是「取值存在 + 结果为空 = 没数据」，
这一步跳过了一种可能（结构/JOIN 错），所以它**只能当参考，不能当结论**。
"""

ACCEPT = "accept"          # 结果可用，直接给用户
REGENERATE = "regenerate"  # 值得带着提示重新生成一次
ASK_USER = "ask_user"      # 重生成只会瞎猜，如实告诉用户缺什么
GIVE_UP = "give_up"        # 预算用完 / 无从下手，如实说明

# 值得再试一次的 issue：成因在 SQL 结构上（层级没展开、表选错），
# 重生成有机会改对。
_WORTH_RETRY = ("STRUCTURALLY_EMPTY", "EMPTY_NO_FILTER")

# 不该重生成的：过滤值本身不存在，再生成只会换一个字面量继续猜，
# 把"查不到"变成"查到别的东西"——比空结果更糟（这条踩过）。
_NO_RETRY = ("VALUE_MISSING",)


def _codes(verify_sig):
    return {i.get("code") for i in ((verify_sig or {}).get("issues") or [])}


def _best_hint(verify_sig):
    """挑最可信的一条结论给重生成用：block 级优先，同级别取第一条。"""
    issues = (verify_sig or {}).get("issues") or []
    for sev in ("block", "warn"):
        for i in issues:
            if i.get("severity") == sev and i.get("message"):
                hint = i["message"]
                if i.get("hint"):
                    hint += "。" + i["hint"]
                return hint
    return (verify_sig or {}).get("summary") or ""


def plan(signals, max_regenerate=1):
    """决定下一步。

    signals:
      verify   {"blocked": bool, "issues": [{code,severity,message,hint}], "summary": str}
      empty    {"action": str}            empty_repair 的结论（只作参考）
      exec     {"error": str, "rows": int}
      static   {"problems": [str]}        sql_review 报出的静态问题
      attempts {"regenerated": int}       已经重新生成过几次

    返回 {"action", "reason", "hint"?, "conflict"?}
    """
    verify = signals.get("verify") or {}
    empty = signals.get("empty") or {}
    exe = signals.get("exec") or {}
    attempts = signals.get("attempts") or {}
    tried = int(attempts.get("regenerated") or 0)
    codes = _codes(verify)
    out = {"action": ACCEPT, "reason": ""}

    # ---- SQL 没跑起来：那是 repair 的活，这里不抢（repair 只在 exec_error 时触发）
    if exe.get("error"):
        return {"action": ACCEPT,
                "reason": "执行报错由 repair_sql 处理，reflect 不介入"}

    # ---- empty_repair 已经改写过 SQL（rewritten_deterministic / rewritten_llm）：
    # 那条路已经用它的结论收尾了，这里再插一脚会破坏
    # 「改写被拒后不再执行」的不变量（selftest_empty_repair 50 条抓到过 2 条红）。
    # 注意：**被 guard 拒掉**的改写也是 rewritten_*，一样不能再动手。
    if (empty.get("action") or "").startswith("rewritten"):
        return {"action": ACCEPT,
                "reason": "empty_repair 已改写过 SQL（%s），reflect 不接管"
                          % empty.get("action")}

    # ---- 校验通过：这才是"可以交给用户"
    if not verify.get("blocked"):
        warns = [i["message"] for i in (verify.get("issues") or [])
                 if i.get("severity") == "warn"]
        return {"action": ACCEPT,
                "reason": "校验通过" + ("（%d 条提示）" % len(warns) if warns else "")}

    # ---- 冲突仲裁：empty_repair 断言"没数据"，但 verify 实查后否定它
    if empty.get("action") == "genuine_empty" and (codes & set(_WORTH_RETRY)):
        out["conflict"] = ("empty_repair 判 genuine_empty，但 verify 实查取值后"
                           "认为过滤值是存在的，按 verify 为准")

    # ---- 过滤值不存在：问用户，不要瞎猜另一个值
    if codes & set(_NO_RETRY):
        return {"action": ASK_USER,
                "reason": "过滤值在库里不存在，重生成只会换一个值继续猜",
                "hint": _best_hint(verify)}

    # ---- 结构性为空 / 无过滤为空：值得带结论重生成一次
    if codes & set(_WORTH_RETRY):
        if tried >= max_regenerate:
            return {"action": GIVE_UP,
                    "reason": "已经重新生成过 %d 次仍不可信" % tried,
                    "hint": _best_hint(verify)}
        out.update({"action": REGENERATE,
                    "reason": "结果被判定为结构性不可信（%s）"
                              % "/".join(sorted(codes & set(_WORTH_RETRY))),
                    "hint": _best_hint(verify)})
        return out

    # ---- 只有 warn 级（截断/维度/形状）：接受，但如实告知
    out["reason"] = "只有提示级问题：" + "；".join(
        i["message"] for i in (verify.get("issues") or [])[:2]
        if i.get("severity") == "warn")
    return out
