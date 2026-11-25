# -*- coding: utf-8 -*-
"""按请求类型校准 token 估算（2026-11-25）。

为什么按类型分开
----------------
`orchestrator.tokens.estimate()` 是按字符分档的粗估（CJK 1 token/字、
ASCII 3.2 字符/token），单一系数对四种结构完全不同的请求误差方向不一样：
打包成一条 user message 的 tools JSON 偏贵、纯中文问题偏便宜、8 轮会话窗口
里夹着 2 轮数据行 JSON。所以这里分别构造四类**代表性样本**，各自算 estimated，
等云端 key 可用时再用 `tokens.measure_tools_budget` / 云端 usage 回填 measured。

四类（对应契约 §8 的预算项）
--------------------------
  a) 决策 prompt + tools 清单   hop1：system + 插件清单 + 可用库 + 指令 + tools
  b) 生成 SQL 的 prompt         表结构拼接，契约硬约束 <2000 字符，1~3 张表
  c) 总结 prompt                hop2：用户指令 + 结果行 JSON（含 verify_summary）
  d) 会话窗口                   8 轮 + 最近 2 轮数据行，3200 字符预算

用法：
    python -m orchestrator.tests.measure_tokens            # 算 + 写 JSON + 打印表
    python -m orchestrator.tests.measure_tokens --stdout   # 只打印，不写盘
    python -m orchestrator.tests.measure_tokens --json results/runs/xxx.json

本轮 measured 一律为 null（**待跑云端**）：任务只要求 estimated 真算出来，
不调模型、不产生费用。回填 measured 时把 ratio 一并写上（measured/estimated）。
"""
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# 显式固定分块开关，保证多次运行/跨机器结果一致（否则 colchunk 分支会变）
os.environ.setdefault("NL2S_COLUMN_CHUNKS", "1")

from orchestrator import registry, router, tokens          # noqa: E402
from plugins.nl2s import prompt_builder as pb              # noqa: E402
from platform_app import context as ctx                    # noqa: E402

DB = "excel_import"
MODEL = "deepseek-flash"
DATE = "2026-11-25"
SCHEMA_VERSION = 1
CATALOG_DIR = os.path.join(_ROOT, "data", "catalog")

# 契约 §8 的硬约束（与 router / context / contract 对齐，不从代码里 import 默认值，
# 免得某天默认值被改掉之后"校准基准"也跟着漂——基准必须是文档承诺的那个数）
SQL_PROMPT_CHARS = 2000      # 契约硬约束：SQL 生成 prompt < 2000 字符
# build_prompt 是「截断到 max_chars」，要满足严格的 "<" 就得少给 1 个字符；
# 否则样本恰好 2000 字符，边界上不算达标，也测不出真实余量。
SQL_PROMPT_MAX_CHARS = SQL_PROMPT_CHARS - 1
TOOLS_BASE_TOKENS = 300      # 2 个插件 300，每多 1 个 +60
HISTORY_CHARS = 3200         # platform_app/context.py 的 HISTORY_CHARS

# 四类样本的 query 固定，保证 estimate 可复现
DECISION_QUERY = "excel_import 库里每个城市的订单数"
SQL_QUESTION = "本月联想小新电脑买了多少台"
SUMMARY_QUERY = "每个城市的订单数"
WINDOW_QUERIES = [
    "本月销售额是多少",
    "每个城市有多少订单",
    "那广州呢",
    "销售额最高的前5个商品",
    "订单 SO202601050001 什么状态",
    "最近7天的退款金额",
    "各渠道的订单数",
    "按销售额排序",
]
SQL_TABLES = ["04_fact_order", "05_fact_order_item", "03_dim_product"]
JOIN_HINTS = [
    "05_fact_order_item.order_id = 04_fact_order.order_id",
    "05_fact_order_item.product_id = 03_dim_product.product_id",
]

MEASURED_NOTE = "待跑云端"


# ---------------------------------------------------------------- 公共
def _entry(estimated, note, **extra):
    """四类统一结构：{estimated, measured, ratio, note} + 证据字段。"""
    item = {
        "estimated": int(estimated),
        "measured": None,
        "ratio": None,
        "measure_note": MEASURED_NOTE,
        "note": note,
    }
    item.update(extra)
    return item


def visible_manifests():
    """模型可见的 manifest（去掉 expose_to_llm=false 的 e2s，与 main.llm_manifests 同口径）。"""
    return {k: v for k, v in registry.manifests().items()
            if v.get("expose_to_llm") is not False}


def _rows(cities, orders):
    return [{"city": c, "orders": o} for c, o in zip(cities, orders)]


# ---------------------------------------------------------------- a) 决策
def measure_decision_prompt():
    """hop1：tools 清单 + 决策 messages 的 estimated。"""
    manifests = visible_manifests()
    tools, info = router.build_tools(manifests)
    msgs = router.decision_messages(DECISION_QUERY, manifests, tools,
                                    available_dbs=[DB, "demo_aftersale"])
    tools_est = tokens.estimate_json(tools)
    prompt_est = tokens.estimate_json(msgs)
    sys_chars = sum(len(m.get("content") or "") for m in msgs)
    return _entry(
        tools_est + prompt_est,
        "hop1 单次请求 = tools 清单 + 决策 messages（system/插件清单/可用库/指令）；"
        "estimate_json 按 JSON 原文估，含 role 等框架字符",
        tools_estimated=tools_est,
        decision_prompt_estimated=prompt_est,
        tools_chars=len(json.dumps(tools, ensure_ascii=False)),
        messages_chars=sys_chars,
        plugin_count=info.get("plugin_count"),
        tier=info.get("tier"),
        budget=info.get("budget"),
        within_budget=info.get("within_budget"),
        plugins=info.get("plugins"),
    )


# ---------------------------------------------------------------- b) SQL prompt
def _sql_samples(max_chars):
    """在给定字符上限下真拼 1/2/3 张表，返回三档样本。"""
    out = []
    for n in (1, 2, 3):
        tables = SQL_TABLES[:n]
        md = [(t, pb.read_table_md(CATALOG_DIR, DB, t)) for t in tables]
        prompt, meta = pb.build_prompt(
            SQL_QUESTION, md, catalog_dir=CATALOG_DIR, db=DB, max_rows=100,
            max_chars=max_chars, join_hints=JOIN_HINTS)
        out.append({
            "tables": tables,
            "chars": len(prompt),
            "estimated": tokens.estimate(prompt),
            "render_mode": meta.get("render_mode"),
            "tables_in_prompt": meta.get("tables_in_prompt"),
            "tables_dropped": meta.get("tables_dropped"),
            "truncated": bool(meta.get("truncated")),
        })
    return out


def measure_sql_prompt():
    """1~3 张表的 SQL 生成 prompt，契约 2000 字符上限下的真实体积。

    两套样本都给：
      - contract_2000：契约 §8 的硬约束（<2000 字符）。实测这一档**已顶满**，
        三张表全部撞上限、被截断到只剩主表——规则头本身就占掉了大半预算；
      - live_6000：代码当前默认（NL2S_MAX_PROMPT_CHARS=6000，切云端后放宽），
        2358 / 2966 / 3708 字符，三张表都能完整进 prompt。

    headline estimated 取 contract_2000 的 2 表样本（契约基线 + 线上最常见形态），
    这样 estimate 与"预算 2000 字符"说的是同一件事。
    """
    contract = _sql_samples(SQL_PROMPT_MAX_CHARS)
    live = _sql_samples(pb.MAX_PROMPT_CHARS)
    rep = contract[1]
    return _entry(
        rep["estimated"],
        "契约 %d 字符上限（拼接实取 %d，满足严格 <）下真拼 1/2/3 张表："
        "三档全部撞上限并被截断到只剩主表（规则头 ~1185 字符占了预算六成），"
        "estimated 取 2 表档 %d 字符；"
        "代码当前默认已放宽到 %d 字符，同题三档为 %s 字符、三表完整，"
        "见 live_samples。两套样本都落盘，便于对照「历史契约预算 vs 当前实际」"
        % (SQL_PROMPT_CHARS, SQL_PROMPT_MAX_CHARS, rep["chars"], pb.MAX_PROMPT_CHARS,
           "/".join(str(s["chars"]) for s in live)),
        samples=contract,
        live_samples=live,
        question=SQL_QUESTION,
        char_budget=SQL_PROMPT_CHARS,
        char_budget_used=SQL_PROMPT_MAX_CHARS,
        live_default_chars=pb.MAX_PROMPT_CHARS,
        saturated_at_contract_budget=True,
    )


# ---------------------------------------------------------------- c) 总结
def measure_summary_prompt():
    """hop2：用户指令 + 结果行 JSON（20 行，超出 8 行摘要形态）。"""
    cities = ["深圳", "广州", "上海", "北京", "杭州", "成都"]
    rows = _rows([cities[i % len(cities)] for i in range(20)],
                 [30 + (i * 7) % 41 for i in range(20)])
    envelope = {
        "ok": True,
        "plugin": "nl2s",
        "data": {
            "columns": ["city", "orders"],
            "rows": rows,
            "row_count": len(rows),
            "verify_summary": "结果覆盖全部城市，无截断、无维度缺失",
        },
        "meta": {"elapsed_ms": 1830, "stages": {"sql_review": "规则预检通过"}},
        "error": None,
    }
    msgs = router.summary_messages(SUMMARY_QUERY, "nl2s", envelope)
    est = tokens.estimate_json(msgs)
    return _entry(
        est,
        "hop2 单次请求 = system 规则头 + 用户指令 + 插件结果 JSON（%d 行，"
        "路由层 _shrink 上限 %d 行 / %d 字符）"
        % (len(rows), router.SUMMARY_ROW_LIMIT, router.SUMMARY_CHAR_LIMIT),
        rows=len(rows),
        messages_chars=sum(len(m.get("content") or "") for m in msgs),
        row_limit=router.SUMMARY_ROW_LIMIT,
        char_limit=router.SUMMARY_CHAR_LIMIT,
    )


# ---------------------------------------------------------------- d) 会话窗口
def measure_conversation_window():
    """8 轮对话 + 最近 2 轮数据行，走 platform_app.context.build_window。"""
    messages = []
    for i, q in enumerate(WINDOW_QUERIES):
        messages.append({"role": "user", "content": q})
        n_rows = 8
        messages.append({
            "role": "assistant",
            "content": "共 %d 行结果，%s（示例回答，用于校准窗口体积）" % (n_rows, q),
            "meta": {"envelope": {"ok": True, "data": {
                "columns": ["city", "orders"],
                "rows": _rows(["深圳", "广州", "上海", "北京", "杭州", "成都",
                               "武汉", "西安"][:n_rows],
                              [30 + i, 28 + i, 25 + i, 22 + i, 18 + i,
                               15 + i, 9 + i, 7 + i]),
            }}},
        })
    win = ctx.build_window(messages, is_followup=True, anchor=WINDOW_QUERIES[0])
    history = win["history"]
    chars = sum(len(m["content"]) for m in history)
    est = tokens.estimate_json(history)
    # 窗口不单独发一次请求：它是叠在决策 prompt 上的。给出叠加后的真实 hop1 体积
    with_hist = router.decision_messages(
        DECISION_QUERY, visible_manifests(), router.build_tools(visible_manifests())[0],
        history=history, available_dbs=[DB])
    return _entry(
        est,
        "8 轮 × (user + assistant + 数据行) → build_window(is_followup=True)："
        "锚点 + 摘要 + 最近 %d 轮，最近 %d 轮带数据行（%d 行/轮）；"
        "字符 %d / 预算 %d"
        % (ctx.TURN_MAX, ctx.DEEP_TURNS, ctx.HISTORY_ROWS, chars, HISTORY_CHARS),
        turns_in=win["stats"]["turns_in"],
        history_msgs=len(history),
        history_chars=chars,
        history_budget=HISTORY_CHARS,
        deep_turns=ctx.DEEP_TURNS,
        history_rows=ctx.HISTORY_ROWS,
        stats=win["stats"],
        decision_with_history_estimated=tokens.estimate_json(with_hist),
        decision_with_history_chars=sum(len(m.get("content") or "") for m in with_hist),
    )


# ---------------------------------------------------------------- 报告
def build_report():
    """四类全算一遍，返回可直接落盘的 dict（纯离线、确定性）。"""
    return {
        "schema_version": SCHEMA_VERSION,
        "date": DATE,
        "model": MODEL,
        "method": "orchestrator.tokens.estimate（CJK 1 token/字，ASCII 3.2 字符/token）",
        "measured_status": MEASURED_NOTE,
        "budgets": {
            "tools_base_tokens": TOOLS_BASE_TOKENS,
            "sql_prompt_chars": SQL_PROMPT_CHARS,
            "sql_prompt_chars_used": SQL_PROMPT_MAX_CHARS,
            "sql_prompt_chars_live_default": pb.MAX_PROMPT_CHARS,
            "history_chars": HISTORY_CHARS,
            "history_turns": ctx.TURN_MAX,
            "history_rows": ctx.HISTORY_ROWS,
            "summary_row_limit": router.SUMMARY_ROW_LIMIT,
            "summary_char_limit": router.SUMMARY_CHAR_LIMIT,
        },
        "categories": {
            "a_decision_prompt_tools": measure_decision_prompt(),
            "b_sql_generation_prompt": measure_sql_prompt(),
            "c_summary_prompt": measure_summary_prompt(),
            "d_conversation_window": measure_conversation_window(),
        },
    }


def write_report(path=None):
    report = build_report()
    out = path or os.path.join(_ROOT, "results", "runs",
                               "token-calibration-20261125.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return out, report


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    path = None
    if "--json" in argv:
        path = argv[argv.index("--json") + 1]
    if "--stdout" in argv:
        print(json.dumps(build_report(), ensure_ascii=False, indent=2))
        return 0
    out, report = write_report(path)
    print("四类请求 token 估算（measured 本轮留 null：%s）" % MEASURED_NOTE)
    print("%-28s %-10s %-10s %s" % ("类别", "estimated", "测点", "备注"))
    for key, item in report["categories"].items():
        metric = item.get("chars") or item.get("messages_chars") or item.get("history_chars")
        if key == "a_decision_prompt_tools":
            metric = "tools%+d" % item["tools_estimated"]
        elif key == "b_sql_generation_prompt":
            metric = "%d字/2表" % item["samples"][1]["chars"]
        elif key == "c_summary_prompt":
            metric = "%d字符" % item["messages_chars"]
        else:
            metric = "%d字/%d轮" % (item["history_chars"], item["turns_in"])
        print("%-28s %-10d %-10s %s" % (key, item["estimated"], metric,
                                        item["note"][:44]))
    print("\n写入：%s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
