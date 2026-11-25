# -*- coding: utf-8 -*-
"""自学习 agent：把「用户纠正」变成可审批的知识候选。

分工（用户 2026-11-21 定稿）：
  - 普通用户：完成**强关联**——上一问 + 上一答 + 纠正句 联合学习，
    信息不够时 agent 反问（用户作答），产出知识候选
  - boss/ops：**审批**——候选只有审批通过才写入知识库，防止越学越乱
  - 本模块只负责"提出候选"，不含任何写知识库的动作

设计要点：
  - 触发用确定性信号（上一条是数据回答 + 纠正句式/「纠正：」前缀），
    不赌 LLM 分类；宁可漏触发（用户还有按钮），不要误触发
  - 联合学习输出**结构化** JSON（类别/诊断/澄清问句/候选），
    候选带 tables/columns 引用，进库前能被程序核对
  - 澄清最多 ROUNDS_MAX 轮：agent 没学明白就明说"存成待办，人工补充"，
    不能无限追问把用户拖死
  - 反问的选项尽量来自真实口径（status_groups/枚举），用户点选而不是打字
"""
import json
import re

CORRECTION_RE = re.compile(
    r"(不对|错了|查错|没查对|不是这个|不是我要|应该是|我说的是|"
    r"重新查|纠正|答案不对|数字不对|口径不对|怎么是)")
ROUNDS_MAX = 2

SYSTEM = """你是业务数据问答系统的「知识纠偏员」。用户对上一个数据回答不满意，
给出了一句纠正。你的任务：
1. 结合【上一问/上一答 SQL/结果摘要/纠正句】，判断错在哪一类：
   metric=口径错, filter=缺过滤条件, join=关联错, entity=取值/实体错, other
2. 决定下一步：
   - 信息足够 → 给出知识候选（一句话规则，供人工审批后进知识库）
   - 信息不够 → 提一个**用户能直接回答**的澄清问题；
     如果选项能从给定枚举/口径里取，必须给 options（用户点选，不让他打字）
3. 规则候选只能引用【真实结构】里存在的表和列（列写成 表名.列名）。
4. 候选必须是**可执行的数据口径**：字段 / 过滤条件 / 聚合 / 关联。
   **禁止**把"遇到某类问题应该怎样回答"的答题策略写成候选
   （例如"询问最多/最高时要做并列处理"这种不属于数据口径，应转为澄清或判定信息不足）。
5. 不确定就不要编。宁可多问一句，也不要把猜测写成规则。
6. **只问缺失且必要的一个点**：纠正里已经说清楚的部分不要重复问；
   例如用户说"按销量排序"，就不要反问"是不是按销量"；只有当确实缺口径/字段时才问。

只输出 JSON，不要解释：
{"category":"filter",
 "diagnosis":"缺了状态过滤",
 "need_clarify":false,
 "clarify":null,
 "candidate":{"kind":"rule","text":"…","tables":["…"],"columns":["表.列"]}}
need_clarify=true 时 candidate 必须为 null，clarify 形如
{"question":"按哪种状态统计？","options":["已完成","已发货","已退款","取消"]}。
"""

# 像"答题策略/元规则"而不是数据口径的候选（这类进知识库只会污染检索）
_META_RULE_RE = re.compile(
    r"(询问|提问|遇到.{0,6}问题|问题时应|回答时|需返回全部|应当先|应该先|"
    r"先按分组|再用等值|如果是问)")
_CONCRETE_RE = re.compile(
    r"(=|!=|<>|>=|<=|SUM\(|COUNT\(|AVG\(|MAX\(|MIN\(|WHERE|GROUP BY|"
    r"order_status|refund_status|status\s*[=:]|字段名|列名)", re.I)


def _looks_meta_rule(text):
    """候选是不是"答题策略"而非可执行口径。"""
    t = (text or "").strip()
    if not t:
        return False
    return bool(_META_RULE_RE.search(t)) and not bool(_CONCRETE_RE.search(t))


def _norm_ref(x, db_name, tables):
    """把候选引用归一化成 catalog 里的裸表名/列名。

    LLM 经常写全限定名 `excel_import.03_dim_product`；知识卡 db 可能为空，
    以前不剥前缀 → 明明存在的表被判"不存在"（用户截图实测）。
    """
    x = str(x or "").strip("` ")
    if not x:
        return x
    if "." in x:
        prefix, rest = x.split(".", 1)
        prefix, rest = prefix.strip("` "), rest.strip("` ")
        if db_name and prefix == db_name:
            return rest
        # 库名未知（或不是本库）时：若后半段就是真实表名，剥掉前缀；
        # 若前半段是真实表名，说明是「表.列」，保持原样。
        if tables and rest in tables:
            return rest
        if tables and prefix in tables:
            return x
    return x


def looks_like_correction(text, prev_has_sql=False):
    """是否触发学习 agent。宁缺勿滥：没有上一条数据回答就绝不触发。"""
    t = (text or "").strip()
    if not prev_has_sql or not t:
        return False
    if t.startswith("纠正："):
        return True
    return bool(CORRECTION_RE.search(t))


def is_cancel(text):
    return (text or "").strip() in ("取消", "算了", "不用了", "不学了")


# 用户纠正的诉求本身就是"结果怎么展示/怎么返回"，不是数据口径。
# 这类在知识库里没有可执行的落脚点（见 SYSTEM 第 4 条：禁止把"遇到某类问题
# 应该怎样回答"写成候选），注定学不会。以前仍会走满 2 轮澄清再拒，
# 用户白答两轮（2026-11-24 线上截图实证：「并列时希望怎么返回？」→ 答完 → 没学明白）。
_DISPLAY_ASK_RE = re.compile(
    r"(并列|都列出来|全列出来|全返回|返回全部|都要|只要一个|只返回一个|"
    r"前\s*\d+\s*(名|条|个|位)|排在前|展示|显示成|格式|分页|怎么返回|如何返回)")

# 中文状态/口径词：出现就说明是数据口径诉求，不是"怎么展示"。
# 没有这一层，「返回全部已退款的订单」会因为"返回全部"被判成展示类。
_STATE_WORDS = ("已退款", "已完成", "已取消", "已发货", "已签收", "未支付",
                "待付款", "待发货", "退款中", "状态", "口径", "包含", "不含")


def looks_like_display_ask(text):
    """是不是「结果怎么展示」的诉求（而不是可执行的数据口径）。

    命中展示类词，且**没有**任何口径特征时才算。两类排除：
      - `_CONCRETE_RE`：字段/操作符/聚合等 SQL 特征；
      - `_STATE_WORDS`：中文状态词（「返回全部已退款订单」是真口径，
        不能因为有个"全部"就被判成展示类）。
    """
    t = (text or "").strip()
    if not t:
        return False
    if _CONCRETE_RE.search(t) or any(w in t for w in _STATE_WORDS):
        return False
    return bool(_DISPLAY_ASK_RE.search(t))


def _parse_json(reply):
    i, j = (reply or "").find("{"), (reply or "").rfind("}")
    if i < 0 or j < 0:
        return None
    try:
        return json.loads((reply or "")[i:j + 1])
    except ValueError:
        return None


def refs_error(candidate, tables, columns_of):
    """候选引用核对。tables=该库全部表名；columns_of(t)=该表全部列名。"""
    if not isinstance(candidate, dict):
        return "候选不是对象"
    if not (candidate.get("text") or "").strip():
        return "候选内容为空"
    for t in (candidate.get("tables") or []):
        if str(t) not in tables:
            return "表 %s 不存在" % t
    for c in (candidate.get("columns") or []):
        c = str(c).strip("` ")
        if "." in c:
            t, col = c.split(".", 1)
            if t not in tables:
                return "表 %s 不存在" % t
            if col not in columns_of(t):
                return "%s 没有列 %s" % (t, col)
        else:
            if not any(c in columns_of(t) for t in tables):
                return "列 %s 不存在" % c
    return ""


def analyze(state, chat_fn, tables=None, columns_of=None, options_hint=None,
            schema_hint=None):
    """联合学习。返回 dict：
      {category, diagnosis, reply, card:{kind,text,tables,columns}|None,
       clarify:{question,options}|None, refs_error, raw_ok}
    chat_fn(messages)->str：LLM 调用（可注入假实现）。
    options_hint：真实口径/枚举（给澄清问题提供可点选项）。
    schema_hint：{表: [列…]}，给模型"真实结构"避免它编表名/列名。
    """
    q = (state.get("question") or "").strip()
    sql = (state.get("sql") or "").strip()
    rows_preview = json.dumps(state.get("rows_preview") or [], ensure_ascii=False)[:400]
    corr = (state.get("correction") or "").strip()
    history = state.get("history") or []
    sem = state.get("semantics") or {}

    payload = {
        "上一问": q, "上一答SQL": sql[:900], "结果摘要": rows_preview,
        "纠正句": corr,
        "此前澄清问答": history[-6:],
        "真实口径提示": {k: sem[k] for k in ("status_groups", "notes") if sem.get(k)},
        "枚举选项提示": options_hint or [],
    }
    if schema_hint:
        payload["可用表"] = sorted(schema_hint.keys())[:12]
        payload["可用字段示例"] = schema_hint
    user = json.dumps(payload, ensure_ascii=False)

    reply = ""
    data = None
    try:
        reply = chat_fn([{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": user}])
        data = _parse_json(reply)
    except Exception as e:  # noqa: BLE001  学习失败不能拖垮对话
        return {"category": "other", "diagnosis": "学习服务异常：%s" % e,
                "reply": "知识纠偏暂时不可用（%s）。这条问答先记下来，稍后再试。"
                         % type(e).__name__,
                "card": None, "clarify": None, "refs_error": "service", "raw_ok": False}

    if not isinstance(data, dict):
        return {"category": "other", "diagnosis": "输出无法解析",
                "reply": "没能理解这次纠正，请换种说法（比如「应该是按已发货统计」）。",
                "card": None, "clarify": None, "refs_error": "parse", "raw_ok": False}

    cat = str(data.get("category") or "other")
    diag = str(data.get("diagnosis") or "").strip()
    need_clarify = bool(data.get("need_clarify"))
    cand = data.get("candidate") if isinstance(data.get("candidate"), dict) else None
    cla = data.get("clarify") if isinstance(data.get("clarify"), dict) else None

    out = {"category": cat, "diagnosis": diag, "raw_ok": True,
           "card": None, "clarify": None, "refs_error": ""}

    if need_clarify or (not cand and isinstance(cla, dict) and cla.get("question")):
        qq = str((cla or {}).get("question") or "").strip()
        opts = [str(x) for x in ((cla or {}).get("options") or [])][:8]
        if options_hint and not opts:
            opts = [str(x) for x in options_hint][:8]
        if "取消" not in opts:
            opts.append("取消")
        if not qq:  # 模型说要多问却没给出问题 → 降级为候选缺失
            out["reply"] = "知道了。这条纠错先记下，需要人工补充口径（暂未生成候选）。"
            return out
        out["clarify"] = {"question": qq, "options": opts}
        out["reply"] = qq + "\n\n（可直接点下面选项，或输入「取消」退出）"
        return out

    if cand and (cand.get("text") or "").strip():
        db_name = (state.get("db") or "").strip()
        known_tables = set(tables or [])
        cand = dict(cand,
                    tables=[_norm_ref(x, db_name, known_tables)
                            for x in (cand.get("tables") or [])],
                    columns=[_norm_ref(x, db_name, known_tables)
                             for x in (cand.get("columns") or [])])

        # 答题策略不是数据口径：直接转澄清，避免把"遇到最多/最高该怎样"写进知识库
        if _looks_meta_rule(cand.get("text")):
            out["refs_error"] = "meta_rule"
            out["clarify"] = {
                "question": ("这条听起来更像「答题策略」，不是可执行的数据口径，"
                             "写进知识库会污染检索。你想改成按哪个字段/过滤条件统计？\n\n"
                             "例如：按销量取前 5 / 只算已完成订单 / 按销售额排序"),
                "options": ["按销量取前5", "只算已完成订单", "按销售额排序", "取消"]}
            out["reply"] = out["clarify"]["question"]
            return out

        if tables is None:
            # 调用方没带 catalog 白名单 → 跳过核对，绝不能拿空集合当白名单：
            # 那会把任何候选都误判成「表不存在」（审批环节还会用真实 catalog 再核一遍）。
            err = ""
        else:
            err = refs_error(cand, tables, columns_of or (lambda t: set()))
        out["refs_error"] = err
        if err:
            # 引用对不上：用人话说清楚 + 给真实表清单 + 可点选项，不再把规则原文怼回去
            tables_hint = "、".join(sorted(tables)[:8]) or "（catalog 未配置）"
            short = (cand.get("text") or "").strip()
            short = short[:48] + ("…" if len(short) > 48 else "")
            out["clarify"] = {
                "question": ("我没能把这条纠正落成可执行规则：引用对不上（%s）。\n\n"
                             "你想改成按哪个字段/过滤条件统计？本库可用的表：%s\n\n"
                             "也可以直接说，例如「销售额只算已完成订单」「按销量取前 5」。"
                             % (err, tables_hint)),
                "options": ["只算已完成订单", "按销量取前5", "取消"]}
            out["reply"] = out["clarify"]["question"]
            return out
        out["card"] = {"kind": str(cand.get("kind") or "rule"),
                       "text": str(cand.get("text")).strip(),
                       "tables": [str(x) for x in (cand.get("tables") or [])],
                       "columns": [str(x) for x in (cand.get("columns") or [])]}
        out["reply"] = ("我理解是这样：%s\n\n"
                        "拟记入知识库的规则：**%s**\n（需 %s 审批后生效）"
                        % (diag or "已对照上一问与纠正。", out["card"]["text"],
                           "boss/ops"))
        return out

    out["reply"] = (diag or "这条纠错先记下来，需要人工补充口径。")
    return out


FIX_SYSTEM = """你是 SQL 修复器。给你一条历史 SQL 和一条规则，按规则改写 SQL。

只输出 JSON：{"sql":"改写后的完整 SQL"}
要求：
- 只做规则要求的修改，其余保持原样
- 不允许出现结构里不存在的表/列
- 输出单条 SELECT，带 LIMIT（明细类不超过 100）
"""


def attempt_fix(old_sql, rule_text, db, chat_fn, execute_fn, max_rows=100):
    """按规则改写历史 SQL 并重跑——「自我纠正」的执行步骤。

    返回 {ok, changed, sql, rows, row_count, error}：
      ok=False  时 sql/rows 为空（改写失败或执行报错），调用方如实告知即可；
      changed   表示新旧结果不同（旧结果没存行，这里只跟执行成败/行数比）。
    execute_fn(sql, db, max_rows) -> (rows, cols, err)，默认用 nl2s 的只读执行。
    """
    if execute_fn is None:
        from plugins.nl2s import db as dbmod
        execute_fn = dbmod.execute
    user = json.dumps({"历史SQL": old_sql[:900], "规则": rule_text},
                      ensure_ascii=False)
    try:
        reply = chat_fn([{"role": "system", "content": FIX_SYSTEM},
                         {"role": "user", "content": user}])
        data = _parse_json(reply) or {}
        new_sql = str(data.get("sql") or "").strip()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "changed": False, "sql": "", "rows": [],
                "row_count": 0, "error": "改写失败：%s" % e}
    if not new_sql:
        return {"ok": False, "changed": False, "sql": "", "rows": [],
                "row_count": 0, "error": "改写结果为空"}
    try:
        from plugins.nl2s import guard
        sql2, err = guard.guard_sql(new_sql, max_rows)
        if err:
            return {"ok": False, "changed": False, "sql": "", "rows": [],
                    "row_count": 0, "error": "修复 SQL 未过安全校验：%s" % err}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "changed": False, "sql": "", "rows": [],
                "row_count": 0, "error": "安全校验异常：%s" % e}
    try:
        rows, cols, ex = execute_fn(sql2, db, max_rows)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "changed": False, "sql": "", "rows": [],
                "row_count": 0, "error": "执行异常：%s" % e}
    if ex:
        return {"ok": False, "changed": False, "sql": sql2, "rows": [],
                "row_count": 0, "error": "执行报错：%s" % str(ex)[:160]}
    rows = rows or []
    return {"ok": True, "changed": bool(rows), "sql": sql2, "rows": rows[:5],
            "row_count": len(rows), "error": ""}


def attempt_family_fix(patterns, rule_text, db, chat_fn, max_rows=100,
                       limit=5, apply_fn=None):
    """用 boss 已验证的规则，把被连带 stale 的整族 SQL 再改一遍。

    为什么在审批时做（而不是纠错时）：此刻fixed_sql已被 attempt_fix 重跑验证，
    是"已验证正确的样例"；用它当 few-shot 去改同族问法，才不会把猜测扩散。

    三条硬边界：
      1. 只转正"改写后重跑成功"的；失败的保持 stale（安全侧，宁可慢也不错答）
      2. 单条异常不影响其他条（失败隔离）；总数限流 limit 条，不让审批等太久
      3. apply_fn(pid, new_sql) 由调用方注入，负责版本 CAS + 快照 + 流水，
         本函数不碰存储，保持纯函数可测

    patterns: [{id, question, sql_text, ...}, ...]（通常是被 suppress 的一族）
    返回 {attempted, fixed, failed, noop, details:[{id, question, ok, error, row_count}]}
    """
    from platform_app.qcache import sql_fingerprint
    out = {"attempted": 0, "fixed": 0, "failed": 0, "noop": 0, "details": []}
    for p in (patterns or [])[:max(0, limit)]:
        pid = p.get("id")
        question = p.get("question") or ""
        old_sql = p.get("sql_text") or ""
        if not pid or not old_sql:
            continue
        out["attempted"] += 1
        fix = attempt_fix(old_sql, rule_text, db, chat_fn, None, max_rows=max_rows)
        item = {"id": pid, "question": question, "ok": bool(fix.get("ok")),
                "error": fix.get("error") or "",
                "row_count": fix.get("row_count") or 0}
        noop = False
        if fix.get("ok") and fix.get("sql"):
            if sql_fingerprint(fix["sql"]) == sql_fingerprint(old_sql):
                # 改写结果与原 SQL 等价 —— 规则多半不适用于这条问法。
                # 这不能算"验证通过"：attempt_fix 的 ok 只代表"能执行"，
                # 原样返回当然也能执行。转正等于把一条可能共犯同样口径错误
                # 的 pattern 重新以 verified=1 上线（审查 P1-1）。
                item["ok"] = False
                item["error"] = "改写后与原 SQL 等价（规则可能不适用），保持 stale"
                noop = True
            elif apply_fn:
                try:
                    apply_fn(pid, fix["sql"])
                except Exception as e:  # noqa: BLE001  存储失败不回滚已改的其他条
                    item["ok"] = False
                    item["error"] = "转正写入失败：%s" % str(e)[:160]
        if item["ok"]:
            out["fixed"] += 1
        elif noop:
            out["noop"] += 1
        else:
            out["failed"] += 1
        out["details"].append(item)
    return out


def tables_from_pattern(v):
    """pattern 的 tables 列可能是 "a,b" / JSON 数组 / 单名——都能解。"""
    if not v:
        return set()
    if isinstance(v, (list, tuple, set)):
        return {str(x) for x in v}
    s = str(v).strip()
    try:
        j = json.loads(s)
        if isinstance(j, list):
            return {str(x) for x in j}
    except ValueError:
        pass
    return {x.strip() for x in s.split(",") if x.strip()}


def retire_unpromoted_patterns(store, ev, replaced, family_fix,
                               main_promote_failed=False, chunk_err=""):
    """审批成功后清理没转正的 stale 族员（2026-11-23 拍板的策略）。

    前提：规则卡已进向量库，慢路径 RAG 兜底——没转正的 stale 行
    （noop / 改写失败 / 超出 limit 没尝试到的族员）是死重，直接硬删，
    不等 90 天 prune。三类保留：
      - chunk_err 非空：规则卡没进库，stale 是唯一防线（reject 同理，
        走不到本函数）；
      - 主 pattern 转正抛异常：状态不明，保守留待 prune 老化；
      - 本来就不在 suppressed 里的行：从不归这张卡管。
    返回删除的 pattern_id 列表（id AUTOINCREMENT 不复用，
    change_log 历史引用不会错位；流水行自带快照，不依赖原行存在）。
    """
    if chunk_err:
        return []
    try:
        promoted = set()
        if replaced and ev.get("pattern_id"):
            promoted.add(int(ev["pattern_id"]))
        for it in (family_fix or {}).get("details", []):
            if not it.get("ok"):
                continue
            try:
                promoted.add(int(it["id"]))
            except (TypeError, ValueError):
                continue
        main_id = None
        try:
            main_id = int(ev.get("pattern_id")) if ev.get("pattern_id") else None
        except (TypeError, ValueError):
            main_id = None
        leftovers = set()
        for x in (ev.get("suppressed") or []):
            try:
                pid = int(x)
            except (TypeError, ValueError):
                continue
            if pid in promoted:
                continue
            if main_promote_failed and pid == main_id:
                continue  # 转正失败状态不明，保守保留
            leftovers.add(pid)
        if not leftovers:
            return []
        ids = sorted(leftovers)
        store.delete_patterns(ids)
        return ids
    except Exception:  # noqa: BLE001  清理失败不影响审批结果
        return []


def withdraw_card(store, card, actor="", reason="", schema_store=None):
    """撤回一张**已审批**的知识卡：删向量块 + 失效相关沉淀 + 消费变更流水。

    为什么需要它（2026-11-23 定）：
      审批写了两处——`query_pattern` 的 SQL 和向量库里的规则块（heading
      `card:<id>`）。`revert_pattern_change` 只动前者，退完慢路径 RAG 仍按
      这张卡生成 SQL，等于"已回退"的系统继续按新规则答题。撤销一次审批
      必须是"删知识"，不是"写回旧 SQL"。

    执行顺序（失败不留半截状态）：
      1. 先删向量块。删不掉就**什么都不改**并返回失败——否则会出现
         "卡还生效、SQL 已失效"的反向漂移；
      2. 再置 pattern stale + verified=0，并消费这张卡的 approve/family_fix
         流水（reverted=1），避免之后回退把它们复活；
      3. 卡状态置 withdrawn，写审计。
    幂等：非 confirmed 状态直接拒绝；重复点撤回不会二次改任何东西。

    schema_store: 测试可注入；不传时按 SCHEMA_DB_PATH/KB_DB_PATH 新建。
    """
    if not card:
        return {"ok": False, "error": "知识卡不存在"}
    cid = int(card["id"])
    status = (card.get("status") or "").strip()
    if status != "confirmed":
        return {"ok": False, "card": cid,
                "error": "只有已审批（confirmed）的知识卡可以撤回；当前状态 %s" % status,
                "hint": "待审批的卡请直接驳回；已撤回的卡无需重复操作"}
    db = card.get("db_name") or ""
    heading = "card:%d" % cid

    chunk_err, deleted, st, own = "", 0, schema_store, False
    try:
        if st is None:
            from pluginlib.schema_store import SchemaStore
            st, own = SchemaStore(), True
        deleted = st.delete(db, headings=[heading])
    except Exception as e:  # noqa: BLE001  知识库不可用要如实返回，不静默成功
        chunk_err = "%s: %s" % (type(e).__name__, e)
    finally:
        if own and st is not None:
            try:
                st.close()
            except Exception:  # noqa: BLE001
                pass

    if chunk_err:
        store.add_audit(None, "learning", "withdraw", {"card": cid, "db": db},
                        False, "删除向量块失败：%s" % chunk_err[:300], 0,
                        user={"id": actor} if actor else None,
                        error_code="KB_DELETE_FAILED")
        return {"ok": False, "card": cid,
                "error": "撤回失败：知识库不可用（%s）" % chunk_err,
                "hint": "修好向量库后重试；当前卡与沉淀都未改动"}

    pids = store.withdraw_card_patterns(
        cid, actor=actor, detail=(reason or "").strip()[:200] or "撤回知识卡")
    store.learning_update(cid, status="withdrawn", updated_by=actor or "")
    store.add_audit(None, "learning", "withdraw",
                    {"card": cid, "db": db, "patterns": pids,
                     "chunks_deleted": deleted, "reason": (reason or "")[:200]},
                    True,
                    "撤回知识卡：删除块 %d，失效沉淀 %d" % (deleted, len(pids)),
                    0, user={"id": actor} if actor else None)
    if deleted:
        note = ("已删除该卡的规则块并失效 %d 条沉淀；后续同样的问题走慢路径"
                "重新生成（不再命中旧缓存）。" % len(pids))
    else:
        # 卡是 confirmed 但库里没有对应块：可能被"重建知识库"清掉了。
        # 不能说"已删除"——如实告知只处理了沉淀。
        note = ("知识库里没有找到该卡的规则块（可能已被重建清掉），"
                "本次只失效了 %d 条沉淀。" % len(pids))
    return {"ok": True, "card": cid, "db": db, "chunks_deleted": deleted,
            "patterns": pids, "status": "withdrawn", "note": note}


def suppress_cache_family(cache, store, sql, db, reason="用户纠正"):
    """纠错时暂停相关缓存：同 SQL 指纹 + **同表族**（问法变体不会共用指纹）。

    为什么不能只按指纹：用户实测——纠正「上个月卖的最多的产品」后，
    换个问法「上个月卖出了什么产品」命中的是另一条相似 pattern，
    错答案 2ms 又回来了。口径错误往往是一族的 pattern 共有的，
    所以按「表族有交集」整族暂停；审批通过替换 SQL 时再按需恢复。
    返回被暂停的 pattern_id 列表。
    """
    from platform_app.qcache import _tables_of
    suppressed = []
    bad = set()
    try:
        pat, _how = cache.lookup_by_sql(sql, db)
        if pat:
            cache.invalidate(pat["id"], reason)
            suppressed.append(pat["id"])
            bad = tables_from_pattern(pat.get("tables")) or _tables_of(sql)
        else:
            bad = _tables_of(sql)
    except Exception:  # noqa: BLE001
        bad = _tables_of(sql)
    if not bad:
        return suppressed
    try:
        # limit 必须显式给大：list_query_patterns 的默认 500 是"看板 top-N"语义，
        # 拿它当全集会让超过 500 条的库漏掉同族 pattern（审查 P0-2 同源）。
        rows = store.list_query_patterns(db, include_stale=True, limit=100000)
    except Exception:  # noqa: BLE001
        return suppressed
    for p in rows:
        try:
            pid = p["id"]
        except (KeyError, TypeError):
            continue
        if pid in suppressed:
            continue
        if p.get("stale"):
            continue
        pt = tables_from_pattern(p.get("tables"))
        if pt & bad:
            cache.invalidate(pid, reason)
            suppressed.append(pid)
    return suppressed


def rebuild_plan(db, schema, index_tables, semantics):
    """把「现有 catalog 索引 + 实时结构」组装成知识块。

    为什么不走导入链路：重建知识库**不应该动数据**，
    collect() 只读结构；中文说明沿用 _index.json 里现成的，
    避免重新调 LLM 把人工措辞冲掉。
    """
    from plugins.e2s import catalog as cat
    descs = {}
    for t in (index_tables or []):
        name = t.get("name")
        if not name:
            continue
        descs[name] = {"zh_desc": t.get("zh_desc") or "",
                       "keywords": t.get("keywords") or [],
                       "columns": {}}
    return cat.build_chunks(db, schema, descs, semantics=semantics,
                            index_tables=index_tables)


def rebuild_knowledge(db, catalog_dir, semantics):
    """执行重建：collect 实时结构 → 组块 → 入向量库 → 刷新 _prompt.md。

    不写业务数据、不重生成中文说明（沿用 _index.json 现成的）。
    返回 (块数, 入库统计 dict)。Ollama 不可用时块仍入库（无向量）。
    """
    import os as _os
    import json as _json
    from plugins.e2s import catalog as cat
    from plugins.e2s import _paths as epaths
    from pluginlib.schema_store import SchemaStore, embed_available

    idx_path = _os.path.join(catalog_dir, db, "_index.json")
    with open(idx_path, encoding="utf-8") as f:
        index = _json.load(f)
    core = epaths.load_core()
    engine = core.make_engine(None)
    try:
        schema = cat.collect(engine, db)
    finally:
        engine.dispose()
    chunks = rebuild_plan(db, schema, index.get("tables"), semantics)
    st = SchemaStore()
    try:
        stat = st.replace_db(db, chunks, do_embed=embed_available())
    finally:
        st.close()
    try:
        cat._atomic_write(
            _os.path.join(catalog_dir, db, "_prompt.md"),
            cat.render_prompt_md(db, index.get("tables"), semantics))
    except Exception:  # noqa: BLE001
        pass
    return len(chunks), stat


def merge_answer(state, answer):
    """把用户对澄清问题的回答并进上下文（联合学习的第二轮输入）。"""
    st = dict(state)
    st["history"] = list(st.get("history") or []) + [
        {"q": state.get("clarify_question") or "", "a": (answer or "").strip()}]
    st["correction"] = ((state.get("correction") or "") + "；补充：" +
                        (answer or "").strip())[:600]
    return st
