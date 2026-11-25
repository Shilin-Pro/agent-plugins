# -*- coding: utf-8 -*-
"""主表仲裁：选表规则判不准时，用一次单跳 LLM 判"问题主体在哪张表"。

为什么需要（2026-11-24）
------------------------
「最近一个月一共有多少订单」：BM25 把 01_dim_category（6.91 分）排在
04_fact_order（3.60 分）前面，"多少订单/订单数"又不在 _METRIC_WORDS 里，
_primary_hint 返回 None → 主表停在维表上。往词表里补词能修这一类，
但每个新业务都要补一轮——长久之计是把"不确定性"交给通用语义理解。

定位：**仲裁层，不是接管层**。
  - 规则/术语表仍是快路径：判得准就 0 LLM；
  - 只有门控触发（主表是维表 + 计数问法/分差接近）才调一次模型；
  - 输出只允许候选表名或 ABSTAIN，失败/超时一律退回 BM25，
    绝不让主链路因为仲裁挂掉。

与 SQL 生成同款惯例：LLM 调用走 dbmod.call_llm（共享熔断器），
插件内部调用不计入编排层 llm_hops（SQL 生成也这样计）。

缓存：data/cache/primary_arbiter/<db>.json，按"归一化问题"存表名，
键上带 catalog 指纹（_index.json + _glossary.json 的 mtime/size）——
catalog 变了旧判定自动作废。省的是同一句话反复花的钱。

开关：NL2S_PRIMARY_ARBITER=0 关闭；PLATFORM_DEGRADED=1（降级模式）强制关。
"""
import json
import os
import re
import time

from . import db as dbmod
from . import selector

# 计数问法：出现就说明要"数数"，主体应该是"被数的东西"所在的表。
# 刻意不与 _METRIC_WORDS 重叠——那些词已让 _primary_hint 返回事实表，
# 主表是事实表时不需要仲裁。
_COUNT_WORDS = (
    "多少", "几个", "几笔", "几次", "几条", "笔数", "总数", "次数",
    "订单数", "客户数", "商品数", "有多少",
)
# 纯清单问法：主体就是花名册（维表），不仲裁（与 selector._DIM_ONLY_WORDS 对齐）。
_LIST_WORDS = ("有哪些", "名单", "清单", "列出", "明细列表")
# top1/top2 分差低于此比例且维表事实表混杂时触发（词面打分说不清谁主体）
_CLOSE_RACE_RATIO = 0.15

DEFAULT_TIMEOUT_S = 10
# 缓存版本必须随"判定逻辑变化"升级（2026-11-24）：候选池从 tables 改成
# pre_cut 后，旧缓存里同问法的判定是旧逻辑产物；指纹只覆盖 catalog 变化，
# 不覆盖代码逻辑变化，不升版本就会一直复用旧答案、新逻辑对缓存题不生效。
CACHE_VERSION = 2
# 仲裁候选池上限：prompt 展示与 parse_reply 校验必须用同一个数，
# 否则池 > 6 时模型看不到第 7 张，却能通过校验"幻觉"出它（实测 bug）。
MAX_CANDIDATES = 8


def enabled():
    """仲裁总开关。降级模式（无模型可用）必须关——仲裁也是一次 LLM 调用。"""
    if os.environ.get("PLATFORM_DEGRADED") in ("1", "true", "True"):
        return False
    return os.environ.get("NL2S_PRIMARY_ARBITER", "1") not in ("0", "false", "False")


def _timeout():
    try:
        return max(3, min(20, int(os.environ.get("NL2S_ARBITER_TIMEOUT")
                                  or DEFAULT_TIMEOUT_S)))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S


# ---------------------------------------------------------------- 门控
def needs_arbitration(detail, question):
    """不确定门：返回 (是否触发, 原因)。

    判得准的题一律放行（0 成本）：
      - 候选为空（NO_SCHEMA_FOUND 由上层处理）；
      - glossary 命中（人工口径已是最高置信信号）；
      - 主表是事实表（金额/流水题，规则 + BM25 的结论几乎不会错）。
    只有"主表是维表"且疑似算数题/分差胶着时才花钱问模型。
    """
    tables = list((detail or {}).get("tables") or [])
    if not tables:
        return False, "no-tables"
    if detail.get("glossary"):
        # 术语命中通常是最强信号，直接放行（0 成本）。但有一个例外
        # （2026-11-24 实测）：术语把主体锁在维表上、而问句是计数问法时
        # 仍要仲裁——「本月联想小新电脑买了多少台」命中"联想小新→
        # 03_dim_product"，但"买了多少台"要数的是 05_fact_order_item.quantity
        # （经 04_fact_order 过滤时间），维表上根本没有销量可数。
        primary0 = str(detail.get("primary") or tables[0])
        q0 = str(question or "")
        if (not selector._is_fact(primary0)
                and any(w in q0 for w in _COUNT_WORDS)
                and not any(w in q0 for w in _LIST_WORDS)):
            return True, "glossary-dim-count"
        return False, "glossary-hit"
    primary = str(detail.get("primary") or tables[0])
    if selector._is_fact(primary):
        return False, "primary-is-fact"
    q = str(question or "")
    is_list = any(w in q for w in _LIST_WORDS)
    is_count = any(w in q for w in _COUNT_WORDS)
    if is_count and not is_list:
        return True, "count-on-dim"
    scores = detail.get("scores") or {}
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    if len(ranked) >= 2:
        top_s, second_s = ranked[0][1], ranked[1][1]
        mixed = (selector._is_fact(ranked[0][0]) != selector._is_fact(ranked[1][0]))
        if top_s > 0 and (top_s - second_s) / top_s < _CLOSE_RACE_RATIO and mixed:
            return True, "close-race"
    return False, ("dim-list" if is_list else "dim-clear")


# ---------------------------------------------------------------- prompt
def _desc_of(t):
    """表条目 → 一句话说明（zh_desc 优先，退回 keywords）。"""
    d = str((t or {}).get("zh_desc") or "").strip()
    if d:
        return d
    kw = [str(k) for k in ((t or {}).get("keywords") or [])[:5] if str(k).strip()]
    return "、".join(kw)


def _candidate_pool(detail, max_candidates=MAX_CANDIDATES):
    """仲裁候选池：优先 k 截断后、连通裁剪前的 pre_cut。

    为什么要 pre_cut（2026-11-24）：detail["tables"] 已经过两轮
    _keep_connected，按"当前主表"裁过——主表判成维表时事实表会被剪光
    （实测「本月联想小新电脑买了多少台」k=5 只剩 03_dim_product +
    01_dim_category 两张，04_fact_order 不在池里，仲裁从残池里挑
    无米之炊）。pre_cut 是"还没做主表假设"的原始候选（BM25 Top-k +
    主表占位），才是仲裁该看的范围。pre_cut 缺失（旧调用方没传）时
    退回 tables，行为向后兼容。
    """
    pre = [str(n) for n in ((detail or {}).get("pre_cut") or []) if n]
    if pre:
        return pre[:max_candidates]
    return [str(n) for n in ((detail or {}).get("tables") or [])][:max_candidates]


def build_messages(question, index, detail, max_candidates=MAX_CANDIDATES):
    """仲裁 prompt：问题 + 已排序候选表 + 一句话说明。无工具、单跳、严格 JSON。

    max_candidates 默认必须与 arbitrate 校验池（_candidate_pool）一致——
    展示范围 < 校验范围时，模型"幻觉"出没见过的表名也会通过 parse_reply。
    """
    tables = {str(t.get("name")): t for t in ((index or {}).get("tables") or [])}
    cand = _candidate_pool(detail, max_candidates)
    lines = []
    for i, n in enumerate(cand, 1):
        lines.append("%d. %s —— %s" % (i, n, _desc_of(tables.get(n))))
    user = (
        "问题：%s\n\n"
        "候选表（按当前算法排序）：\n%s\n\n"
        "要求：\n"
        "- primary 必须是上面候选表名之一；都不合适则填 ABSTAIN\n"
        "- 判断依据：问题的主体（要数的东西、要看的记录）存在哪张表里。\n"
        "  例：「有多少订单」的主体是订单记录 → 订单流水表，不是分类/客户字典。\n"
        "- 只输出一行 JSON，不要解释、不要 markdown 代码块。\n\n"
        "输出格式：{\"primary\": \"表名\", \"reason\": \"不超过15字\"}"
        % (str(question or ""), "\n".join(lines))
    )
    return [
        {"role": "system",
         "content": ("你是数据表路由仲裁器。根据问题判断答案主体在哪张表，"
                     "只输出一行 JSON。")},
        {"role": "user", "content": user},
    ]


def parse_reply(text, candidates):
    """解析仲裁回复。只认候选表名；ABSTAIN/解析失败/幻觉表名 → None（退回 BM25）。"""
    s = str(text or "").strip()
    if "```" in s:                      # 剥 markdown 围栏
        m = re.search(r"```(?:json)?\s*(.+?)```", s, re.S)
        if m:
            s = m.group(1).strip()
    obj = None
    try:
        obj = json.loads(s)
    except ValueError:
        m = re.search(r"\{[^{}]*\}", s, re.S)   # 模型可能带了解释前缀
        if m:
            try:
                obj = json.loads(m.group(0))
            except ValueError:
                obj = None
    if not isinstance(obj, dict):
        return None
    p = str(obj.get("primary") or "").strip()
    if not p or p.upper() == "ABSTAIN":
        return None
    return p if p in set(candidates) else None


# ---------------------------------------------------------------- 缓存
def _cache_path(catalog_dir, db, cache_dir=None):
    """缓存文件路径。cache_dir 显式指定时用之（评测隔离用），否则
    放 <catalog 上级>/cache/primary_arbiter/ 下。"""
    if cache_dir:
        return os.path.join(cache_dir, "%s.json" % db)
    root = os.path.dirname(os.path.abspath(catalog_dir or "") or ".")
    return os.path.join(root, "cache", "primary_arbiter", "%s.json" % db)


def fingerprint(catalog_dir, db):
    """catalog 指纹：_index.json + _glossary.json 的 (mtime, size)。

    catalog 变了（新表入库/术语改了）旧判定自动失效——仲裁结论跟着 catalog 走。
    """
    parts = []
    for fn in ("_index.json", "_glossary.json"):
        p = os.path.join(catalog_dir or "", db or "", fn)
        try:
            st = os.stat(p)
            parts.append("%s:%d:%d" % (fn, st.st_mtime_ns, st.st_size))
        except OSError:
            parts.append("%s:-" % fn)
    return "|".join(parts)


def _norm_q(question):
    return re.sub(r"\s+", "", str(question or "")).lower()[:120]


def cache_get(path, question, fp):
    """读缓存。path 为完整缓存文件路径（_cache_path 的返回值）。"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if data.get("version") != CACHE_VERSION:
        return None
    hit = (data.get("entries") or {}).get(_norm_q(question))
    if not hit or hit.get("fp") != fp:
        return None
    return str(hit.get("primary") or "") or None


def cache_put(path, question, fp, primary):
    """原子写入；顺带清掉指纹已过期的旧条目（catalog 改了判定就没意义了）。"""
    data = {"version": CACHE_VERSION, "entries": {}}
    try:
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        if old.get("version") == CACHE_VERSION and isinstance(old.get("entries"), dict):
            data["entries"] = {k: v for k, v in old["entries"].items()
                               if isinstance(v, dict) and v.get("fp") == fp}
    except (OSError, ValueError):
        pass
    data["entries"][_norm_q(question)] = {
        "primary": str(primary), "fp": fp,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- 主入口
def arbitrate(question, db, catalog_dir, index, detail, timeout_s=None,
              cache_dir=None):
    """跑一次完整仲裁。返回 dict（永远不抛异常——仲裁失败=退回 BM25）。

    cache_dir：缓存目录覆盖（评测隔离用）；None 走默认位置。

    返回字段：
      fired        门控是否触发
      gate         触发/放行原因
      primary      仲裁出的表名（None=没判出来或没触发）
      pool         仲裁候选池（pre_cut 优先；没触发时无此字段）
      cached       是否命中已有缓存（0 LLM）
      cache_saved  本次判定结果是否写入了缓存
      ms           本次仲裁耗时
      reply/error  模型原话 / 失败原因（截断，进 trace 用）
    """
    t0 = time.time()

    def _out(**kw):
        kw.setdefault("ms", int((time.time() - t0) * 1000))
        kw.setdefault("fired", False)
        kw.setdefault("primary", None)
        kw.setdefault("cached", False)
        kw.setdefault("cache_saved", False)
        return kw

    try:
        ok, why = needs_arbitration(detail, question)
        if not ok:
            return _out(gate=why)
        cand = _candidate_pool(detail)
        if not cand:
            return _out(gate=why)
        fp = fingerprint(catalog_dir, db)
        cpath = _cache_path(catalog_dir, db, cache_dir)
        hit = cache_get(cpath, question, fp)
        if hit:
            return _out(fired=True, gate=why, primary=hit, cached=True,
                        pool=cand)
        msgs = build_messages(question, index, detail)
        try:
            reply = dbmod.call_llm(msgs, timeout=int(timeout_s or _timeout()))
        except Exception as e:  # noqa: BLE001  网络/熔断/配置缺失 → 退回 BM25
            return _out(fired=True, gate=why, pool=cand,
                        error="%s: %s" % (type(e).__name__, str(e)[:100]))
        primary = parse_reply(reply, cand)
        out = _out(fired=True, gate=why, primary=primary, pool=cand,
                   reply=str(reply or "")[:120])
        if primary:
            out["cache_saved"] = cache_put(cpath, question, fp, primary)
        return out
    except Exception as e:  # noqa: BLE001  门控自身异常也不能影响主链路
        return _out(gate="error", error="%s: %s" % (type(e).__name__, str(e)[:100]))


# ---------------------------------------------------------------- 自测
if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    _HERE = os.path.dirname(os.path.abspath(__file__))     # plugins/nl2s
    _ROOT = os.path.dirname(os.path.dirname(_HERE))        # agent-plugins/
    cat = os.path.join(_ROOT, "data", "catalog")
    db = sys.argv[1] if len(sys.argv) > 1 else "excel_import"
    q = sys.argv[2] if len(sys.argv) > 2 else "最近一个月一共有多少订单"
    index = selector.load_index(cat, db)
    glo = selector.load_glossary(cat, db)
    rel = selector.load_relations(cat, db)
    d1 = selector.select_tables_detail(q, index, glossary=glo, relations=rel)
    print("仲裁前 primary=%s (%s)  tables=%s"
          % (d1.get("primary"), d1.get("primary_source"), d1.get("tables")))
    info = arbitrate(q, db, cat, index, d1)
    print("仲裁：%s" % json.dumps(info, ensure_ascii=False))
    if info.get("primary"):
        d2 = selector.select_tables_detail(q, index, glossary=glo, relations=rel,
                                           primary_override=info["primary"])
        print("仲裁后 primary=%s (%s)  tables=%s"
              % (d2.get("primary"), d2.get("primary_source"), d2.get("tables")))
