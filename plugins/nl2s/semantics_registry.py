# -*- coding: utf-8 -*-
"""口径 Registry：口径的唯一读取入口（2026-11-25，P1 指标）。

为什么要有它
------------
口径散在三处手写副本里，各读各的：
  1. 语义层 data/semantics/<db>.json   —— 指标快路径用（expr/synonyms/filters/dims）
  2. 术语表 data/catalog/<db>/_glossary.json —— 选表/拼 prompt 用（terms→tables/formula）
  3. 红线   data/catalog/<db>/_rules.json    —— 生成 SQL 时强制注入
  4. FAQ     data/faq/<db>/*.md              —— 口径问答（RAG 精确层）

副本之间会漂移：改了口径但没人改另一份，于是同一个词在不同路径下算法不同
（实测踩过：退款算不算销售额，快路径与 LLM 路径给出两个数）。

本模块只做读取统一：一处 load，全部派生。写入仍由各自工具负责，
但 fingerprint(db) 把四份内容一起哈希，任何一份变了版本号就变——
缓存/知识块的失效判断靠它，不再靠人记得去失效。

用法
----
    from plugins.nl2s import semantics_registry as reg
    reg.load("excel_import")        # 聚合字典（带缓存，按文件 mtime 失效）
    reg.get_metric("excel_import", "paid_sales")
    reg.get_terms("excel_import")   # [{terms, tables, formula}]
    reg.get_rules("excel_import")   # {kept, dropped}
    reg.fingerprint("excel_import") # 16 位十六进制，四份内容任一变化即变

    # 2026-11-26（P0-3a）：治理层——approved 指标的版本化编译产物
    reg.get_approved_metrics("excel_import")   # 只含 status=approved 的指标
    reg.compile("excel_import")                # 返回产物 dict 并写 data/semantics/compiled/
    reg.load_compiled("excel_import")          # 读回落盘产物（不存在返回 None）

CLI：
    python -m plugins.nl2s.semantics_registry excel_import           # 摘要+指纹
    python -m plugins.nl2s.semantics_registry --compile excel_import # 生成编译产物

设计约束
--------
- 只读：load/fingerprint/get_* 不写任何文件、不改口径内容；唯一显式写路径是
  compile()/--compile 生成衍生编译产物（不动四份口径源文件）。
- 容错：任一文件缺失/损坏都不抛异常，返回空结构并记进 sources，
  避免少一个 FAQ 文件整个平台起不来。
- 稳定：fingerprint 用规范化 JSON（排序键、紧凑分隔符）哈希，同内容必同值。
"""
import hashlib
import json
import os
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
DATA = os.path.join(_ROOT, "data")
SEM_DIR = os.path.join(DATA, "semantics")
CAT_DIR = os.path.join(DATA, "catalog")
FAQ_DIR = os.path.join(DATA, "faq")

_CACHE = {}          # db -> {"at": float, "mtime": float, "data": dict}
_CACHE_TTL_S = 2.0   # 文件系统 mtime 精度兜底


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def paths(db):
    """四类口径文件的路径（不保证存在）。"""
    return {
        "semantics": os.path.join(SEM_DIR, db + ".json"),
        "glossary": os.path.join(CAT_DIR, db, "_glossary.json"),
        "rules": os.path.join(CAT_DIR, db, "_rules.json"),
        "faq_dir": os.path.join(FAQ_DIR, db),
    }


def _faq_files(db):
    d = paths(db)["faq_dir"]
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".md"))
    except OSError:
        return []
    return [os.path.join(d, n) for n in names]


def _db_mtime(db):
    ps = paths(db)
    stamps = []
    for p in (ps["semantics"], ps["glossary"], ps["rules"]):
        try:
            stamps.append(os.path.getmtime(p))
        except OSError:
            stamps.append(0.0)
    for p in _faq_files(db):
        try:
            stamps.append(os.path.getmtime(p))
        except OSError:
            stamps.append(0.0)
    return max(stamps) if stamps else 0.0


def load(db):
    """聚合四类口径。带 mtime 缓存；缺失项以空结构占位并记在 sources。"""
    db = (db or "").strip()
    if not db:
        return {"db": "", "sources": {}, "semantics": {}, "glossary": [],
                "rules": {}, "faq": []}
    now = time.time()
    hit = _CACHE.get(db)
    if hit and (now - hit["at"]) < _CACHE_TTL_S and hit["mtime"] == _db_mtime(db):
        return hit["data"]
    ps = paths(db)
    sem = _read_json(ps["semantics"]) or {}
    gl = _read_json(ps["glossary"]) or {}
    rl = _read_json(ps["rules"]) or {}
    faq = []
    for p in _faq_files(db):
        txt = _read_text(p)
        if txt.strip():
            faq.append({"file": os.path.basename(p), "text": txt})
    data = {
        "db": db,
        "sources": {
            "semantics": os.path.exists(ps["semantics"]),
            "glossary": os.path.exists(ps["glossary"]),
            "rules": os.path.exists(ps["rules"]),
            "faq_files": len(faq),
        },
        "semantics": sem,
        "glossary": gl.get("glossary") or [],
        "rules": rl,
        "faq": faq,
    }
    _CACHE[db] = {"at": now, "mtime": _db_mtime(db), "data": data}
    return data


def get_semantics(db):
    return load(db).get("semantics") or {}


def get_metrics(db):
    return (get_semantics(db).get("metrics") or [])


def get_metric(db, key_or_name):
    """按 key 或中文名找指标（synonyms 也命中）。找不到返回 None。"""
    q = (key_or_name or "").strip()
    if not q:
        return None
    for m in get_metrics(db):
        if m.get("key") == q or m.get("name") == q:
            return m
        if q in (m.get("synonyms") or []):
            return m
    return None


def get_approved_metrics(db):
    """只返回 status=approved 的指标（未标注 status 按 draft 处理）。

    快路径编译产物与灰度切换必须以此为准——"approved 无 golden 不得上线"
    由 semantics_lint 硬阻断，本函数只做过滤，不重复判定。
    """
    out = []
    for m in get_metrics(db):
        if (m.get("status") or "draft") == "approved":
            out.append(m)
    return out


def get_dimensions(db):
    return (get_semantics(db).get("dimensions") or {})


def get_status_groups(db):
    return (get_semantics(db).get("status_groups") or {})


def get_terms(db):
    """术语表条目：[{terms, tables, formula}]。"""
    return load(db).get("glossary") or []


def get_rules(db):
    """红线规则：{kept:[...], dropped:[...], ...}。"""
    return load(db).get("rules") or {}


def get_faq(db):
    """[{file, text}]，按文件名排序。"""
    return load(db).get("faq") or []


def _canon(obj):
    """规范化 JSON：排序键、紧凑分隔符——同内容必同字符串。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def fingerprint(db):
    """四类口径内容的联合指纹（16 位）。

    任何一份内容变化 ⇒ 指纹变化，缓存/知识块据此失效；
    不依赖 mtime（复制/回滚也能正确反映内容差异）。
    """
    d = load(db)
    blob = _canon({
        "db": d["db"],
        "semantics": d["semantics"],
        "glossary": d["glossary"],
        "rules": d["rules"],
        "faq": [{"file": f["file"], "text": f["text"]} for f in d["faq"]],
    })
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


COMPILED_DIR = os.path.join(SEM_DIR, "compiled")

# 指标状态机（V1.1 §4.4）：draft 仅供验证；approved 可进快路径；deprecated 禁新任务。
STATUSES = ("draft", "approved", "deprecated")


def _hash_obj(obj):
    """单个来源内容的短哈希（与 fingerprint 同算法，便于定位是哪一份变了）。"""
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def compile(db, out_dir=None, write=True):
    """生成 approved 指标的版本化编译产物（V1.1 §4.4 / P0-3a）。

    产物带 registry_version（=fingerprint(db)）与四份来源的独立指纹，
    只收 approved 指标；未批准指标不进入产物（灰度期由调用方回退 raw）。
    产物写 data/semantics/compiled/<db>.json（write=False 时只返回不落盘，
    供单测用 tmp 目录）。
    """
    d = load(db)
    sem = d["semantics"]
    approved = []
    for m in get_metrics(db):
        if (m.get("status") or "draft") != "approved":
            continue
        approved.append({
            "key": m["key"], "name": m.get("name"),
            "status": "approved", "version": int(m.get("version") or 1),
            "owner": m.get("owner") or "",
            "expr": m.get("expr"), "unit": m.get("unit"),
            "base": m.get("base"), "use": m.get("use") or [],
            "split_metric": m.get("split_metric"),
            "split_note": m.get("split_note"),
            "filters": m.get("filters") or [],
            "dims": m.get("dims") or [],
            "synonyms": m.get("synonyms") or [],
            "golden_sql": m.get("golden_sql") or [],
            "approval_basis": m.get("approval_basis") or "",
        })
    artifact = {
        "schema_version": 1,
        "db": db,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "registry_version": fingerprint(db),
        "source_fingerprints": {
            "semantics": _hash_obj(sem),
            "glossary": _hash_obj(d["glossary"]),
            "rules": _hash_obj(d["rules"]),
            "faq": _hash_obj([{"file": f["file"], "text": f["text"]}
                              for f in d["faq"]]),
        },
        "status_groups": sem.get("status_groups") or {},
        "joins": sem.get("joins") or {},
        "join_order": sem.get("join_order") or [],
        "dimensions": sem.get("dimensions") or [],
        "metrics": approved,
    }
    if write:
        out_dir = out_dir or COMPILED_DIR
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, db + ".json")
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            json.dump(artifact, f, ensure_ascii=False, indent=2)
            f.write("\n")
    return artifact


def load_compiled(db):
    """读回落盘编译产物；不存在/损坏返回 None（调用方回退 raw）。"""
    p = os.path.join(COMPILED_DIR, db + ".json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def list_dbs():
    """有语义层配置的库名（排序）。"""
    try:
        names = os.listdir(SEM_DIR)
    except OSError:
        return []
    return sorted(os.path.splitext(n)[0] for n in names
                  if n.endswith(".json") and not n.startswith("_"))


def main(argv=None):
    """CLI：打印口径摘要与指纹；--compile 生成 approved 指标的编译产物。

        python -m plugins.nl2s.semantics_registry excel_import
        python -m plugins.nl2s.semantics_registry --compile excel_import
    """
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    do_compile = "--compile" in argv
    rest = [a for a in argv if a != "--compile"]
    db = rest[0] if rest else "excel_import"
    d = load(db)
    print("db=%s fingerprint=%s" % (db, fingerprint(db)))
    print("sources=%s" % json.dumps(d["sources"], ensure_ascii=False))
    print("metrics=%d approved=%d dims=%d glossary=%d rules_kept=%d faq_files=%d"
          % (len(get_metrics(db)), len(get_approved_metrics(db)),
             len(get_dimensions(db)), len(get_terms(db)),
             len((get_rules(db).get("kept") or [])), len(get_faq(db))))
    if do_compile:
        art = compile(db)
        p = os.path.join(COMPILED_DIR, db + ".json")
        print("compiled=%s registry_version=%s metrics=%d"
              % (p, art["registry_version"], len(art["metrics"])))
        for m in art["metrics"]:
            print("  - %s v%s owner=%s golden=%d"
                  % (m["key"], m["version"], m["owner"], len(m["golden_sql"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
