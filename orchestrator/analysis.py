# -*- coding: utf-8 -*-
"""数据分析：把结果行解读成人话。

## 为什么单独做

之前"直接渲染表格"跳过了 LLM，解决了慢和说错的问题，
但导致另一个问题：**客服/运营看不懂表格**。

所以不是"要不要 LLM"，而是**什么时候要**：

  - 用户明说要分析  -> 调 LLM 分析
  - 用户看不懂追问  -> 调 LLM 解释上一轮数据
  - 只是要数据      -> 直接渲染表格，0 秒

## 关键：喂给模型的数据要完整，但**不能带 PII**

analyze() 拿的是 **raw envelope**，不是 brief 版。
之前踩过坑：传 brief envelope 给 LLM，sql 变成 "<str>"，模型只能瞎猜。

但完整 ≠ 原样：最多 50 行姓名/手机号/地址直接进云端 prompt 是硬伤
（审计 P1 #6）。所以 `_payload` 里先过一层 `pii.mask_rows`——
模型仍看得到"这一列是客户姓名、有多少人"，只是看不到具体值。

## 为什么从 platform_app 搬到这里

以前 `orchestrator/main.py` 反向 `from platform_app import analysis`，
编排层依赖平台层，分层是倒的（审计 C3）。
分析是"组装 prompt 给模型"的能力，天然属于 orchestrator；
platform_app/analysis.py 现在只是一层兼容 re-export。
"""
import json

try:
    from . import pii
except ImportError:  # 允许直接跑
    import pii  # type: ignore

# 分析时最多喂多少行（分析需要看整体分布，不能只给 5 行）
ANALYZE_ROWS = 50

ANALYSIS_SYSTEM = """你是数据分析助手。用户拿到了一份查询结果，需要你解读。

规则：
1. **只依据给出的数据说话**。不要编造数字，不要推测没有的字段。
2. 如果数据里只有一列且每行都一样，直接说"分布均匀"，不要硬编意义。
3. **必须说明数据是按什么维度统计的**（看列名，不要臆测）。
4. 结构：一句话结论 -> 2~3 个关键数字 -> 如果有异常/值得注意的点再说。
5. 中文，简短，不要长篇大论。不要重写 SQL，不要贴原始 JSON。
6. 数据里形如 `***` 的值是已脱敏的个人信息，不要试图还原或猜测。
"""


def _payload(query, data, row_limit=ANALYZE_ROWS, mask=True):
    """构造给模型的数据包：完整行 + 列名 + 行数（PII 已脱敏）。"""
    if not isinstance(data, dict):
        return {"data": data}
    out = {}
    cols = data.get("columns")
    if cols:
        out["columns"] = cols
    rows = data.get("rows")
    if isinstance(rows, list):
        out["row_count"] = len(rows)
        sample = rows[:row_limit]
        out["rows"] = pii.mask_rows(sample) if mask else sample
        if len(rows) > row_limit:
            out["_dropped"] = len(rows) - row_limit
    elif rows is not None:
        out["rows"] = rows
    if data.get("sql"):
        out["sql"] = str(data["sql"])[:600]
    return {"query": query, "result": out}


def needs_analysis(text):
    """用户是不是在要分析。"""
    t = text or ""
    markers = ("分析", "解读", "怎么看", "什么意思", "说明什么", "有没有问题",
               "异常", "趋势", "为什么", "原因", "建议", "看出来", "结论",
               "总结一下", "帮我理解", "看不懂")
    return any(m in t for m in markers)


def analyze(query, data, call_llm, timeout=60):
    """让模型分析结果。返回 (分析文本, info)。

    call_llm: 由调用方注入（避免本模块直接依赖 llm 实现）。
    """
    import time
    payload = _payload(query, data)
    msgs = [{"role": "system", "content": ANALYSIS_SYSTEM},
            {"role": "user", "content":
             "用户问题：%s\n\n查询结果：\n%s"
             % (query, json.dumps(payload, ensure_ascii=False, default=str))}]
    t0 = time.time()
    text = call_llm(msgs, timeout=timeout)
    return text, {"elapsed_ms": int((time.time() - t0) * 1000),
                  "prompt_chars": len(msgs[1]["content"]),
                  "rows_fed": len(payload["result"].get("rows") or [])
                  if isinstance(payload.get("result"), dict) else 0,
                  "masked": True}
