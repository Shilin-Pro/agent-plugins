# -*- coding: utf-8 -*-
"""e2s 插件主体：Excel/CSV → MySQL 表 → 写 catalog。

职责边界（契约第 6 节，硬约束）：
  ✅ 读 Excel/CSV、清洗、推断类型、建表、灌数、生成 catalog 元数据
  ❌ 不碰自然语言、不生成 SQL、不执行 SELECT（一句 SELECT 都没有 —— 只有
     COUNT(*) 和 DISTINCT 取样，那是为了写 catalog 元数据，不是查询接口）

绝不抛异常：run() 用 pluginlib.validate.guarded 包过，任何异常都变成
{"ok": false, "error": {...}} 信封（契约第 4 节规则 1）。
"""
from . import _paths  # noqa: F401  必须最先 import，它负责修 sys.path

import glob
import json
import os
import re
import time

from pluginlib.validate import guarded, load_manifest

from . import catalog as cat

PLUGIN_DIR = _paths.PLUGIN_DIR
MANIFEST = load_manifest(PLUGIN_DIR)

# 契约外，但 e2s 需要：可接受的扩展名
ALLOWED_EXTS = (".xlsx", ".xlsm", ".xls", ".csv", ".txt")
# 和 core.resolve_files 保持一致：跳过本工具自己生成的 schema 文本
EXCLUDE_NAMES = {"schema_prompt.txt"}


# --------------------------------------------------------------------------
# 导入边界（审计 P0 #1 / P1 #16）
# --------------------------------------------------------------------------
# e2s 是"本地文件 -> 数据库"的通道。不给边界的话，boss 一句"把 D 盘导一下"
# 就能把本机任意目录的 csv/txt 读进库，再通过 nl2s 查出来 —— 等于文件读取后门。
# 默认只允许 data/uploads（e2s 的工作目录），要放开必须显式配置。
DEFAULT_UPLOAD_DIR = os.path.join(_paths.DEFAULT_DATA_DIR, "uploads")


def _env_int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default


MAX_FILES = max(1, _env_int("E2S_MAX_FILES", 20))
MAX_FILE_MB = max(1, _env_int("E2S_MAX_FILE_MB", 50))
MAX_TOTAL_MB = max(1, _env_int("E2S_MAX_TOTAL_MB", 200))

# 默认保护的表：这些表除了 e2s 建表，还被别的子系统「拥有」，
# DROP 重建会把别人的状态数据一起抹掉（审计 P0-1 / 文档 §4）。
#   03_dim_product —— stock-flow 状态机主表：stock-flow 用 ALTER 把它扩成
#                     三态（producing/on_sale/sold）并加了 stock_qty 语义，
#                     一次 e2s 重导入就退回两态、库存归零。
# 需要覆盖时显式传 overwrite=true，或把它从 E2S_PROTECTED_TABLES 里删掉（设为空串表示不保护）。
DEFAULT_PROTECTED_TABLES = ("03_dim_product",)


def protected_tables():
    """受保护表清单（小写比较）。

    E2S_PROTECTED_TABLES 取值语义：
      未配置              → 用 DEFAULT_PROTECTED_TABLES（保护 stock-flow 主表）
      配了表名（; 或 , 分隔）→ 自定义清单
      配成 none / off / -  → 显式关闭保护

    注意 `_paths.read_env_value` 在"没配"时返回空串（不是 None），
    所以这里不能拿空串当"显式关闭"，否则默认保护会静默失效——
    那正是本次要修的 bug。
    """
    raw = os.environ.get("E2S_PROTECTED_TABLES")
    if raw is None:
        raw = _paths.read_env_value("E2S_PROTECTED_TABLES")
    raw = (raw or "").strip()
    if not raw:
        names = DEFAULT_PROTECTED_TABLES
    elif raw.lower() in ("none", "off", "-", "0", "false"):
        names = ()
    else:
        parts = [x.strip() for x in raw.replace("\n", ";").replace(",", ";").split(";")]
        names = tuple(p for p in parts if p)
    return {n.lower() for n in names}


def _is_truthy(v):
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("1", "true", "yes", "on", "y")


def allowed_roots():
    """允许导入的根目录列表（realpath）。"""
    raw = (os.environ.get("E2S_ALLOWED_ROOTS") or "").strip()
    if not raw:
        raw = _paths.read_env_value("E2S_ALLOWED_ROOTS") or ""
    parts = [x.strip().strip('"').strip("'") for x in
             raw.replace("\n", ";").replace(",", ";").split(";")]
    roots = [p for p in parts if p] or [DEFAULT_UPLOAD_DIR]
    return [os.path.realpath(os.path.expanduser(p)) for p in roots]


def _within_roots(path, roots):
    rp = os.path.realpath(path)
    for r in roots:
        if rp == r or rp.startswith(r + os.sep):
            return True
    return False


class E2SError(Exception):
    """带错误码的插件异常，run() 统一转信封。"""

    def __init__(self, code, message, hint=""):
        super(E2SError, self).__init__(message)
        self.code = code
        self.message = message
        self.hint = hint


def _trace(ctx):
    fn = (ctx or {}).get("trace")
    return fn if callable(fn) else (lambda msg: None)


def _meta(elapsed_ms, **extra):
    m = {"elapsed_ms": int(elapsed_ms), "plugin": MANIFEST["name"],
         "version": MANIFEST["version"]}
    m.update(extra)
    return m


def _ok(data, elapsed_ms, **extra):
    return {"ok": True, "data": data, "meta": _meta(elapsed_ms, **extra)}


def _fail(code, message, hint, elapsed_ms, **extra):
    from pluginlib.envelope import ERRORS
    if code not in ERRORS:
        code = "INTERNAL"
    return {"ok": False,
            "error": {"code": code, "message": str(message),
                      "hint": hint or ERRORS[code]},
            "meta": _meta(elapsed_ms, **extra)}


# --------------------------------------------------------------------------
# 路径解析
# --------------------------------------------------------------------------
def resolve_inputs(path, roots=None):
    """把 path 展开成 [(绝对路径, 显示名)]。

    path 可以是：
      单个文件            data.xlsx
      目录                递归找目录下所有支持的表格文件
      通配符              data/*.csv
      上面几种用 ; 或换行分隔
    找不到任何文件抛 FILE_NOT_FOUND；找到但不是支持格式抛 UNSUPPORTED_FORMAT。

    边界（审计 P0 #1 / P1 #16）：
      - 只允许 ALLOWED_ROOTS（默认 data/uploads）下的文件，按 realpath 判断，
        符号链接逃不出去；
      - 单次最多 MAX_FILES 个文件、单文件 MAX_FILE_MB、合计 MAX_TOTAL_MB；
      - 越界的文件不静默跳过，进 rejected 一起返回，让调用方看得见。
    返回 (found, unsupported, missing, rejected)。
    """
    raw = str(path or "").strip()
    if not raw:
        raise E2SError("BAD_PARAMS", "path 不能为空", "传文件路径或目录路径")

    pats = [p.strip().strip('"') for p in raw.replace("\n", ";").split(";")]
    pats = [p for p in pats if p]
    if not pats:
        raise E2SError("BAD_PARAMS", "path 不能为空", "传文件路径或目录路径")

    roots = [os.path.realpath(os.path.expanduser(r))
             for r in (roots if roots is not None else allowed_roots())]

    found, seen, missing, unsupported, rejected = [], set(), [], [], []
    total = [0]

    def reject(p, reason):
        rejected.append({"file": os.path.basename(p) or p, "reason": reason})

    def add(p):
        ap = os.path.abspath(p)
        rp = os.path.realpath(ap)
        if not _within_roots(rp, roots):
            reject(ap, "路径不在允许目录内")
            return
        if len(found) >= MAX_FILES:
            reject(ap, "超过单次文件数上限 %d" % MAX_FILES)
            return
        try:
            size = os.path.getsize(rp)
        except OSError:
            size = 0
        if size > MAX_FILE_MB * 1024 * 1024:
            reject(ap, "单文件超过 %dMB" % MAX_FILE_MB)
            return
        if total[0] + size > MAX_TOTAL_MB * 1024 * 1024:
            reject(ap, "本次总大小超过 %dMB" % MAX_TOTAL_MB)
            return
        if rp in seen:
            return
        seen.add(rp)
        total[0] += size
        found.append((rp, os.path.basename(rp)))

    for pat in pats:
        if os.path.isdir(pat):
            if not _within_roots(pat, roots):
                reject(pat, "目录不在允许目录内")
                continue
            for root, _dirs, files in os.walk(pat):
                for fn in sorted(files):
                    if fn in EXCLUDE_NAMES:
                        continue
                    ext = os.path.splitext(fn)[1].lower()
                    if ext in ALLOWED_EXTS:
                        add(os.path.join(root, fn))
                    elif ext:
                        unsupported.append(fn)
            continue

        if any(ch in pat for ch in "*?["):
            # 先卡静态前缀再 glob：否则 `C:/Users/**/*.csv` 会先把全盘扫一遍，
            # 才轮到"路径不允许"的判断。
            prefix = os.path.dirname(os.path.abspath(pat))
            if not _within_roots(prefix, roots):
                reject(pat, "通配符目录不在允许目录内")
                continue
            hits = [p for p in glob.glob(pat, recursive=True) if os.path.isfile(p)]
            hits.sort()
            for p in hits:
                ext = os.path.splitext(p)[1].lower()
                if ext in ALLOWED_EXTS and os.path.basename(p) not in EXCLUDE_NAMES:
                    add(p)
                elif ext:
                    unsupported.append(os.path.basename(p))
            continue

        if os.path.isfile(pat):
            ext = os.path.splitext(pat)[1].lower()
            if ext in ALLOWED_EXTS:
                add(pat)
            else:
                unsupported.append(os.path.basename(pat))
            continue

        missing.append(pat)

    if not found:
        if rejected:
            raise E2SError(
                "PATH_NOT_ALLOWED",
                "路径被拒绝：%s"
                % "；".join("%s(%s)" % (r["file"], r["reason"]) for r in rejected[:5]),
                "允许的根目录：%s。需要放开时设 E2S_ALLOWED_ROOTS（分号分隔）"
                % "、".join(roots))
        if unsupported:
            raise E2SError(
                "UNSUPPORTED_FORMAT",
                "不支持的文件格式：%s（只支持 %s）"
                % ("、".join(unsupported[:5]), " / ".join(ALLOWED_EXTS)),
                "把文件另存为 .xlsx 或 .csv 再试")
        raise E2SError(
            "FILE_NOT_FOUND",
            "找不到文件或目录：%s" % "；".join(missing[:5]),
            "检查路径拼写；路径要用绝对路径，含空格时整条引起来")
    return found, unsupported, missing, rejected


def parse_all(core, files, trace):
    """解析所有文件 → [{file, sheets:[{table_hint, df, sheet, notes}]}]。

    解析失败的文件不抛出，记进 failed，最后随结果返回。
    """
    parsed, failed = [], []
    for fpath, fname in files:
        try:
            infos = core.read_excel_robust(fpath, None)
        except SystemExit:
            # core 用 die() 报错，die 会 sys.exit —— 必须在这里拦住，
            # 否则一个坏文件会把整个进程带走，违反「绝不抛异常」。
            failed.append({"file": fname, "error": "解析失败（core.die）"})
            trace("解析失败（core.die）: %s" % fname)
            continue
        except Exception as e:                      # noqa: BLE001
            failed.append({"file": fname, "error": "%s: %s" % (type(e).__name__, e)})
            trace("解析异常 %s: %s" % (fname, e))
            continue

        usable = [i for i in infos if i.df is not None and len(i.df)]
        if not usable:
            failed.append({"file": fname, "error": "没有可用数据行"})
            continue
        parsed.append({"file": fname, "path": fpath, "sheets": usable})
    return parsed, failed


def _load_semantics(db):
    """读该库的业务口径（人工维护）。没有就返回 None，不报错。"""
    p = os.path.join(_paths.DEFAULT_DATA_DIR, "semantics", db + ".json")
    try:
        with open(p, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _ingest_chunks(db, chunks, trace):
    """把知识块写进向量库（和 kb 同一个 sqlite，独立表 schema_chunk）。

    失败绝不能让导入失败：数据已经进库、catalog 也写好了，
    只是"检索体验"退化成 BM25。如实返回原因。
    """
    if not chunks:
        return {"ok": False, "error": "没有可入库的知识块"}
    try:
        from pluginlib.schema_store import SchemaStore, embed_available
        # 先探一次 Ollama：不可用就直接只存文本，别为 20 个块各等一次超时
        do_embed = embed_available()
        st = SchemaStore()
        try:
            stat = st.replace_db(db, chunks, do_embed=do_embed)
        finally:
            st.close()
        if not do_embed:
            stat["embed_error"] = "Ollama 不可用：仅入库文本，检索降级为关键词"
        trace("知识块入库：%s" % json.dumps(stat, ensure_ascii=False))
        return dict(stat, ok=True, chunks=len(chunks))
    except Exception as e:  # noqa: BLE001
        trace("知识块入库失败（不影响导入）：%s: %s" % (type(e).__name__, e))
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


# MySQL 里"同名异写"的类型别名，物理上是同一个类型，不能当成结构变更。
# 踩过的坑（2026-11-24）：SQLAlchemy inspector 读 `INT` 列返回 `INTEGER()`，
# str() 得到 "INTEGER"；而 core 推断出的是 "INT" → 每次 upsert 都误报
# 「字段类型不一致：customer_id(INTEGER→INT)」，导致 mode=upsert 100% 不可用。
# 只做"同一个类型的不同写法"归一，不做跨类型兼容（TINYINT→INT 仍算变更）。
_TYPE_ALIAS = {
    "INTEGER": "INT", "INT4": "INT", "MIDDLEINT": "MEDIUMINT",
    "INT8": "BIGINT", "SERIAL": "BIGINT",
    "DEC": "DECIMAL", "NUMERIC": "DECIMAL", "FIXED": "DECIMAL",
    "BOOL": "TINYINT", "BOOLEAN": "TINYINT",
    "CHARACTER": "CHAR", "NCHAR": "CHAR", "NATIONAL CHAR": "CHAR",
    "CHARACTER VARYING": "VARCHAR", "VARCHAR2": "VARCHAR", "NVARCHAR": "VARCHAR",
    "DOUBLE PRECISION": "DOUBLE", "REAL": "FLOAT",
}


def _type_family(t):
    """类型名归一：去长度/精度/collation/unsigned，再把别名映射到规范名。

    SQLAlchemy 的 `str(type)` 会带上一堆与"类型是否变了"无关的修饰：
        INTEGER()                        → "INTEGER"
        TEXT COLLATE utf8mb4_unicode_ci  → 带排序规则
        INTEGER UNSIGNED                 → 带符号性
    这些都不是结构变更，必须剥掉，否则 upsert 会被误拦（两种都实测踩过）。
    """
    s = str(t or "")
    s = re.sub(r"\(.*?\)", "", s)                        # (32) / (10, 2) / ('a','b')
    s = re.sub(r"\s+COLLATE\s+\S+", "", s, flags=re.I)   # COLLATE utf8mb4_unicode_ci
    s = re.sub(r"\b(UNSIGNED|ZEROFILL|BINARY)\b", "", s, flags=re.I)
    name = " ".join(s.upper().split())
    return _TYPE_ALIAS.get(name, name)


def _check_upsert_shape(engine, db, tname, profiles):
    """增量前预检：表存在 + 列集合/大类一致。不一致拒绝，要求 mode=import。

    用户拍板的结构变更策略（2026-11-24）：不自动 ALTER TABLE、不隐式丢列。
    增量语义必须窄且可预测。忽略物理列 _id/_imported_at 与水位线两列
    _batch_id/_synced_at（2026-11-25：这两列由 ensure_watermark 幂等补齐，
    不属于业务结构变更；文件里出现同名列反而要拦——见下）。

    返回 error 字符串；None 表示可以增量。
    """
    from sqlalchemy import inspect as sa_inspect
    try:
        insp = sa_inspect(engine)
        if not insp.has_table(tname, schema=db):
            return "表 `%s` 不存在，无法增量；请先 mode=import 建表" % tname
        old = {c["name"]: str(c["type"]) for c in
               insp.get_columns(tname, schema=db)}
    except Exception as e:  # noqa: BLE001
        return "读取现有表结构失败：%s" % e

    physical = {"_id", "_imported_at", "_batch_id", "_synced_at"}
    old_biz = {k: v for k, v in old.items() if k not in physical}
    new_biz = {p.name: str(p.dtype) for p in profiles
               if p.name not in physical}
    # 文件里自带 _ 开头的系统列是另一种错：业务数据冒充系统列，
    # 写进去会被 catalog 过滤（查不到），静默丢一列，所以这里要拦。
    sys_clash = sorted(p.name for p in profiles
                       if str(p.name).startswith("_"))
    if sys_clash:
        return ("文件列名 %s 与 e2s 系统列（下划线开头）冲突；"
                "请重命名后再导入" % sys_clash)

    missing = sorted(set(new_biz) - set(old_biz))    # 新文件多出来
    gone = sorted(set(old_biz) - set(new_biz))       # 新文件缺了
    if missing or gone:
        return ("列集合不一致：新增 %s / 缺失 %s；增量不接受结构变更，"
                "请用 mode=import 全量覆盖（overwrite=true）"
                % (missing or "无", gone or "无"))

    changed = [k for k in old_biz
               if _type_family(old_biz[k]) != _type_family(new_biz[k])]
    if changed:
        return ("字段类型不一致：%s；请用 mode=import 全量覆盖"
                % ", ".join("%s(%s→%s)" % (k, old_biz[k], new_biz[k])
                            for k in changed[:5]))
    return None


def _pick_business_key(tname, df, core):
    """从新文件推断业务主键：列名形如 *_id + 实体对得上表名。

    与 catalog.detect_pk 的区别：**不把"唯一性=1"当作选键条件**。
    增量文件里主键可能重复（同一 id 多行），那正是要去重的对象——
    若在这里因重复就判"无主键"，用户只会看到误导性的报错。
    唯一性/NULL 交给 _dedup_by_key 处理，职责分离。
    """
    try:
        from . import catalog as cat
        if len(df) <= 0:
            return ""
        rows = len(df)
        # 让每个候选列看起来都"唯一"，只保留 detect_pk 的列名/实体判据
        cols = [{"name": str(c), "n_distinct": rows} for c in df.columns]
        return cat.detect_pk(tname, {"rows": rows, "cols": cols})
    except Exception:  # noqa: BLE001
        return ""


def _dedup_by_key(df, key):
    """按业务主键去重：保留最后一行（后面覆盖前面），NULL 主键直接拒绝。

    为什么保留最后一行：增量文件里同一 id 出现多次，通常是"后修订覆盖前
    记录"，文件行序即时间序——drop_duplicates(keep='last') 符合直觉。
    不静默保留第一行，也不静默丢弃 NULL（NULL 主键无法参与唯一约束，
    多个 NULL 会在 MySQL UNIQUE 下重复入库，必须显式报错）。

    返回 (干净df, {"dropped": n, "null_rows": n})；null_rows>0 由上层报错。
    """
    import pandas as pd
    s = df[key]
    null_rows = int(s.isna().sum())
    dup_rows = int(s.duplicated(keep="last").sum())
    clean = df.drop_duplicates(subset=[key], keep="last").reset_index(drop=True)
    return clean, {"dropped": dup_rows, "null_rows": null_rows}


def _new_batch_id():
    """批次号：b + 本地时间戳 + 6 位随机，一次 e2s run 一个批次。

    同一 run 写多张表共用同一个 batch_id——跨表撕裂（§2.1-4：订单进了、
    明细没进）将来靠"同批次跨表"识别；现在先把号发出来。
    """
    import uuid
    return "b%s-%s" % (time.strftime("%Y%m%d%H%M%S"), uuid.uuid4().hex[:6])


def _verify_batch_stamp(engine, db, table, batch_id, expected):
    """批次提交与数据水位线的一致性核对（2026-11-25 切片 A 的验收点）。

    对账两条：
      1. 库里 `_batch_id = 本批` 的行数 == 调用方报告的落库行数
         （import: inserted 总数；upsert: inserted+updated——更新行也重新
         打戳，所以两条路都等于"本批写到的行"）；
      2. 这些行的 `_synced_at` 不得为 NULL。

    不一致说明写入实际落点和报告不符（典型：P0-3 chunk 半写入——前几块
    已 commit、后面 die）。判定结果如实进信封，不让"报成功但数据缺角"
    继续静默。查询/断连等异常不算"不一致"，单独记 error 供排查。

    已知盲区（如实记录）：计数对账发现不了"第二个 UNIQUE 索引把更新
    打到别的行"（增量审查 P0-1）——那种情况行数恰好对得上，戳也打上了。
    要堵它需要建索引前自检，属 §3 第一批-1，不在本切片。
    """
    from sqlalchemy import text
    try:
        with engine.connect() as c:
            c.execute(text("USE `%s`" % db))
            stamped = c.execute(text(
                "SELECT COUNT(*) FROM `%s` WHERE `_batch_id` = :bid"
                % table), {"bid": batch_id}).scalar()
            null_ts = c.execute(text(
                "SELECT COUNT(*) FROM `%s` WHERE `_batch_id` = :bid "
                "AND `_synced_at` IS NULL" % table),
                {"bid": batch_id}).scalar()
        return {"table": table, "expected": int(expected),
                "stamped": int(stamped or 0), "synced_null": int(null_ts or 0),
                "consistent": int(stamped or 0) == int(expected)
                              and int(null_ts or 0) == 0}
    except Exception as e:                          # noqa: BLE001
        return {"table": table, "expected": int(expected), "stamped": None,
                "synced_null": None, "consistent": False,
                "error": "%s: %s" % (type(e).__name__, e)}


def table_name_for(stem, idx, par, table_param, n_files, n_usable,
                   n_sheets_in_file=1):
    """表名规则：

      显式 table 参数：
        - 整批只有 1 张表 → 直接用 table
        - 否则 → table_<序号>
      没给 table：
        - 文件名（去扩展名）规范化后直接用；
        - 只有「同一个文件里有多个 sheet」才追加 sheet 名后缀，
          否则文件名 xxx.csv 会被拼成 xxx_csv（csv 是格式名，不是业务名）。
    """
    core = par["core"]
    if table_param:
        if n_usable == 1:
            return table_param
        return "%s_%d" % (table_param, idx + 1)

    base = core.normalize_col_name(stem, idx)
    if base.startswith("n_") and stem and stem[0].isdigit():
        base = base[2:]
    if n_sheets_in_file > 1:
        return ("%s_%s" % (base, core.normalize_col_name(par["sheet_name"], idx)))[:64]
    return base[:60]


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def _run(params, ctx):
    """契约入口逻辑：把 E2SError 先转成信封，再交给 guarded 兜底别的异常。

    顺序很重要：guarded 只认识「普通异常 → INTERNAL」，
    而 FILE_NOT_FOUND / UNSUPPORTED_FORMAT / PARSE_FAILED 这些是有语义的
    错误码（契约第 4 节错误码总表），必须在这里就转掉，不能让它掉进 INTERNAL。
    """
    t0 = time.time()
    try:
        return _run_impl(params, ctx, t0)
    except E2SError as e:
        trace = _trace(ctx)
        trace("[%s] %s" % (e.code, e.message))
        return _fail(e.code, e.message, e.hint, (time.time() - t0) * 1000)


def _run_impl(params, ctx, t0):
    trace = _trace(ctx)
    mode = str(params.get("mode") or "import").strip().lower()
    if mode not in ("inspect", "import", "upsert"):
        raise E2SError("BAD_PARAMS",
                       "mode 只能是 inspect / import / upsert（收到 %r）" % mode,
                       "传 mode=inspect（预演）、import（全量覆盖）或 upsert（增量增改）")

    # 审计 P0 #2：契约 ctx.dry_run=True 必须是「预演」，不能建库/DROP/灌数。
    # 统一成与 mode=inspect 完全相同的路径：不连数据库、只返回结构。
    dry_run = bool((ctx or {}).get("dry_run"))
    if dry_run and mode != "inspect":
        mode = "inspect"
        trace("ctx.dry_run=True：按 inspect 模式预演，不写库")

    db = str(params.get("db") or "").strip()
    if not db:
        raise E2SError("BAD_PARAMS", "db 不能为空", "传目标数据库名，例如 db=demo")
    if not all(ch.isalnum() or ch in "_$" for ch in db):
        raise E2SError("BAD_PARAMS", "db 名只能是字母数字下划线（收到 %r）" % db,
                       "换一个合法的库名，例如 sales_2026")

    table_param = str(params.get("table") or "").strip()
    if table_param and not all(ch.isalnum() or ch in "_$" for ch in table_param):
        raise E2SError("BAD_PARAMS", "table 名只能是字母数字下划线（收到 %r）" % table_param,
                       "换一个合法的表名，例如 orders")

    catalog_dir = (ctx or {}).get("catalog_dir") or _paths.DEFAULT_CATALOG_DIR

    # ---- 1. 定位文件 ----
    files, unsupported, missing, rejected = resolve_inputs(params.get("path"))
    trace("找到 %d 个文件：%s" % (len(files), ", ".join(f[1] for f in files[:8])))

    try:
        core = _paths.load_core()
    except ImportError as e:
        raise E2SError("INTERNAL", str(e), "设置环境变量 E2S_CORE_DIR 指向 excel2mysql.py 目录")

    # ---- 2. 解析 ----
    parsed, failed = parse_all(core, files, trace)
    if not parsed:
        raise E2SError(
            "PARSE_FAILED",
            "所有文件都解析不出表头/没有有效行：%s"
            % ("；".join("%s(%s)" % (f["file"], f["error"]) for f in failed[:5]) or "未知"),
            "确认第一行附近有表头，且不是空表或纯图片")

    # ---- 3. 展开成「待导入的 sheet 列表」----
    jobs = []
    for p in parsed:
        for info in p["sheets"]:
            jobs.append({"core": core, "file": p["file"], "path": p["path"],
                         "df": info.df, "sheet_name": info.name,
                         "notes": list(info.notes)})

    n_usable = len(jobs)
    sheets_per_file = {}
    for job in jobs:
        sheets_per_file[job["file"]] = sheets_per_file.get(job["file"], 0) + 1
    for idx, job in enumerate(jobs):
        stem = os.path.splitext(job["file"])[0]
        job["table"] = table_name_for(stem, idx, job, table_param,
                                      len(files), n_usable,
                                      sheets_per_file.get(job["file"], 1))

    # ---- 4. 类型推断（单个文件 + 单 sheet 时可以用单表 LLM；批量走整库推断）----
    use_llm = "auto"
    if dry_run or mode == "inspect":
        # 只探测时不该花 LLM 的钱，也不该改全局缓存
        use_llm = "never"

    if use_llm != "never":
        try:
            core.clear_llm_cache()
        except Exception:
            pass

    _infer_profiles(core, jobs, use_llm, trace)

    # ---- 5. inspect：只返回结构，不写库 ----
    if mode == "inspect":
        out_tables = []
        for job in jobs:
            out_tables.append({
                "name": job["table"],
                "rows": int(len(job["df"])),
                "cols": int(job["df"].shape[1]),
                "file": job["file"],
                "sheet": job["sheet_name"],
                "columns": [{"name": p.name, "type": p.dtype,
                             "nullable": bool(p.nullable), "semantic": p.semantic}
                            for p in job["profiles"]],
                "notes": job["notes"],
            })
        data = {"db": db, "mode": "inspect", "tables": out_tables,
                "files": [f[1] for f in files],
                "failed_files": failed,
                "wrote_db": False}
        if unsupported:
            data["skipped_unsupported"] = unsupported
        if rejected:
            data["skipped_rejected"] = rejected
        return _ok(data, (time.time() - t0) * 1000, notes="inspect 模式未写库")

    # ---- 6. 建库 ----
    try:
        engine = core.make_engine(None)
        core.ensure_database(engine, db)
    except Exception as e:                          # noqa: BLE001
        raise E2SError("DB_UNAVAILABLE",
                       "连不上 MySQL 或建库失败：%s" % e,
                       "检查 MySQL 是否启动、账号密码是否正确")

    # ---- 7. 建表 + 灌数（或增量 upsert）----
    # 保护表预检：必须在 drop_and_create 之前拦，DROP 之后什么都晚了。
    # upsert 不 DROP 但会覆盖已有行的字段，同样要拦——保护表是给其它
    # 子系统存状态用的，任何写入路径都不该改它。
    protect = protected_tables()
    if protect:
        hit = [j["table"] for j in jobs
               if str(j.get("table") or "").lower() in protect]
        allow_overwrite = _is_truthy(params.get("overwrite")) or _is_truthy(
            (ctx or {}).get("overwrite"))
        if hit and not allow_overwrite:
            raise E2SError(
                "TABLE_PROTECTED",
                "以下表被保护，%s 会覆盖其数据：%s"
                % ("增量写入" if mode == "upsert" else "导入会 DROP 重建并丢失其它子系统的状态数据",
                   "、".join(hit)),
                "确认要写入就传 overwrite=true；或从 E2S_PROTECTED_TABLES 里移除该表")
    created, db_failed = [], []
    # ---- 7.0 数据水位线（2026-11-25）：一次 run 一个批次，跨表共用 ----
    # 只在真写库时发号；inspect/dry_run 不产生批次。
    batch_id = _new_batch_id()
    synced_at = None
    try:
        import datetime as _dt
        synced_at = _dt.datetime.now()
    except Exception:                               # noqa: BLE001
        synced_at = None
    batch_tables = []
    try:
        for job in jobs:
            tname = job["table"]
            try:
                if mode == "upsert":
                    # 增量：预检结构 → 推断业务主键 → 建 UNIQUE → ON DUPLICATE
                    err = _check_upsert_shape(
                        engine, db, tname, job["profiles"])
                    if err:
                        # 结构不匹配是整批语义错误（不是单行失败），必须
                        # 直接抛给调用方——塞进 failed_files 会变成
                        # partial:true 的"成功"，用户以为数据更新了。
                        raise E2SError("SCHEMA_MISMATCH",
                                       "%s：%s" % (tname, err),
                                       "传 mode=import（overwrite=true）做全量覆盖")
                    coerced = core.coerce_for_mysql(job["df"], job["profiles"])
                    key = _pick_business_key(tname, coerced, core)
                    if not key:
                        raise E2SError(
                            "NO_BUSINESS_KEY",
                            "表 `%s` 推断不出业务主键（需要形如 *_id 的列名）" % tname,
                            "手工保证列名规范后重传，或用 mode=import 全量覆盖")
                    # 按主键去重：批内重复保留最后一行；NULL 主键拒绝入库
                    coerced, dedup = _dedup_by_key(coerced, key)
                    if dedup["null_rows"]:
                        raise E2SError(
                            "NO_BUSINESS_KEY",
                            "表 `%s` 的 %s 有 %d 行为 NULL，不能作为增量主键"
                            % (tname, key, dedup["null_rows"]),
                            "补齐主键值后重传，或用 mode=import 全量覆盖")
                    core.ensure_unique_key(engine, db, tname, key)
                    # 水位线：老表可能没有 _batch_id/_synced_at，幂等补列
                    core.ensure_watermark(engine, db, tname)
                    stat = core.upsert_data(engine, db, tname, coerced, key=key,
                                            batch_id=batch_id,
                                            synced_at=synced_at)
                    stat["dedup_dropped"] = dedup["dropped"]
                    # 一致性对账：落库行数以库为准，不认内存计数
                    verify = _verify_batch_stamp(
                        engine, db, tname, batch_id,
                        stat.get("stamped",
                                 stat["inserted"] + stat["updated"]))
                    batch_tables.append(dict(verify))
                    created.append({
                        "name": tname, "rows": stat["rows"],
                        "inserted": stat["inserted"], "updated": stat["updated"],
                        "dedup_dropped": dedup["dropped"],
                        "key": key,
                        "batch_id": batch_id,
                        "cols": int(job["df"].shape[1]),
                        "file": job["file"], "sheet": job["sheet_name"],
                        "ddl": "(upsert: 未重建表结构)"})
                    trace("增量 %s：新增 %d / 更新 %d / 去重丢弃 %d（键=%s，批次=%s）"
                          % (tname, stat["inserted"], stat["updated"],
                             dedup["dropped"], key, batch_id))
                else:
                    job["ddl"] = core.drop_and_create(
                        engine, db, tname, job["profiles"], add_batch=True)
                    coerced = core.coerce_for_mysql(job["df"], job["profiles"])
                    n = core.insert_data(engine, db, tname, coerced,
                                         batch_id=batch_id, synced_at=synced_at)
                    verify = _verify_batch_stamp(engine, db, tname,
                                                 batch_id, int(n))
                    batch_tables.append(dict(verify))
                    created.append({"name": tname, "rows": int(n),
                                    "cols": int(job["df"].shape[1]),
                                    "batch_id": batch_id,
                                    "file": job["file"], "sheet": job["sheet_name"],
                                    # DDL 带回去：页面上要能看见"到底建成了什么 SQL"，
                                    # 也便于贴给 DBA 复核。截断在服务端做。
                                    "ddl": job.get("ddl") or ""})
                    trace("导入 %s：%d 行 x %d 列（批次=%s）"
                          % (tname, n, job["df"].shape[1], batch_id))
            except SystemExit:
                db_failed.append({"table": tname, "file": job["file"],
                                  "error": "写入失败（core.die）"})
            except E2SError:
                # 契约级错误（结构不匹配/无主键/保护表）不能被降级成
                # partial 成功——那会让用户以为增量更新生效了。
                raise
            except Exception as e:                  # noqa: BLE001
                db_failed.append({"table": tname, "file": job["file"],
                                  "error": "%s: %s" % (type(e).__name__, e)})
                trace("导入 %s 失败：%s" % (tname, e))

        # ---- 8. 写 catalog（契约第 7 节）----
        cat_root = os.path.abspath(catalog_dir)
        if dry_run:
            cat_info = {"catalog_path": os.path.join(cat_root, db),
                        "index_path": None, "md_files": [], "tables": [],
                        "skipped": "dry_run"}
        else:
            try:
                cat_info = cat.generate(core, db, cat_root,
                                        tables=[c["name"] for c in created] or None,
                                        trace=trace, use_llm=(use_llm != "never"),
                                        engine=engine,
                                        # 业务口径来自语义层（人工维护），
                                        # 和结构一起切块，才可能被 RAG 召回
                                        semantics=_load_semantics(db))
            except Exception as e:                  # noqa: BLE001
                # catalog 失败不该让「数据已经进库」这件事变成 ok:false，
                # 但必须把错误带回去，让调用方知道 nl2s 用不了这个库。
                cat_info = {"catalog_path": os.path.join(cat_root, db),
                            "index_path": None, "md_files": [], "tables": [],
                            "error": "%s: %s" % (type(e).__name__, e)}
                trace("catalog 生成失败：%s" % e)

            # ---- 8.1 切块入向量库（和 kb 同一个 sqlite，独立表）----
            # 放在 catalog 之后：块的内容来自 schema/descs/index，catalog 写成功才准。
            # 失败不影响导入结果，但要带回 knowledge 让上层看得见。
            chunks = cat_info.pop("chunks", None) if isinstance(cat_info, dict) else None
            if isinstance(cat_info, dict):
                cat_info["knowledge"] = _ingest_chunks(db, chunks, trace)
    finally:
        try:
            engine.dispose()
        except Exception:
            pass

    # ---- 9. 汇总 ----
    total_rows = sum(c["rows"] for c in created)
    all_failed = failed + db_failed
    data = {
        "db": db,
        "tables": created,
        "catalog_path": cat_info.get("catalog_path"),
        "catalog_index": cat_info.get("index_path"),
        "catalog_md_count": len(cat_info.get("md_files") or []),
        # 知识入库结果：{ok, chunks, inserted, updated, skipped, embedded, deleted}
        "knowledge": cat_info.get("knowledge") or {},
        # 本库特有规则：{kept, dropped, items}；生成→核对→复核都过才进库
        "rules": cat_info.get("rules") or {},
        "rules_path": cat_info.get("rules_path") or "",
        "total_rows": total_rows,
        "source_files": [f[1] for f in files],
        "failed_files": all_failed,
        "mode": mode,
        "wrote_db": True,
        # partial：有文件没导进去。以前这种情况照样 ok:true，
        # 用户看到"导入成功"就以为全进来了（审计 P2 #24）。
        "partial": bool(all_failed or rejected),
    }
    # ---- 9.1 批次与水位线（2026-11-25，additive 契约扩展）----
    # verified=false ≠ ok:false：数据可能已部分落库，硬失败会掩盖
    # failed_files 里已有的真相；对账结果如实带出，由调用方决策。
    data["batch"] = {
        "batch_id": batch_id,
        "synced_at": synced_at.isoformat(sep=" ") if synced_at else None,
        "verified": all(t.get("consistent") for t in batch_tables)
        if batch_tables else None,
        "tables": batch_tables,
    }
    bad = [t for t in batch_tables if not t.get("consistent")]
    if bad:
        data.setdefault("warnings", []).append(
            "批次 %s 有 %d 张表水位线对账不一致（stamped≠expected 或 _synced_at 为空），"
            "明细见 batch.tables——典型原因是分块写入中途失败" % (batch_id, len(bad)))
    if all_failed:
        data["warnings"] = ["%d 个文件/表导入失败，明细见 failed_files"
                            % len(all_failed)]
    if unsupported:
        data["skipped_unsupported"] = unsupported
    if missing:
        data["skipped_missing"] = missing
    if rejected:
        data["skipped_rejected"] = rejected
    if cat_info.get("error"):
        data["catalog_error"] = cat_info["error"]

    elapsed = (time.time() - t0) * 1000
    if not created:
        return _fail("PARSE_FAILED",
                     "没有建出任何表：%s"
                     % ("；".join("%s(%s)" % (f.get("table") or f.get("file"),
                                             f.get("error")) for f in db_failed[:5])
                        or "未知"),
                     "看 failed_files 里的具体错误；确认文件不是空表", elapsed,
                     db=db)
    return _ok(data, elapsed)


def _infer_profiles(core, jobs, use_llm, trace):
    """推断字段类型。

    批量时走 core 的「整库 LLM 推断」——一次性把所有表的真实表名给 LLM，
    它才能把外键猜对（逐表推断会造出不存在的表名，实测踩过）。
    单个文件单 sheet 时用 profile_table 的单表模式即可。
    """
    if use_llm == "never":
        for job in jobs:
            job["profiles"] = [core.profile_column(c, job["df"][c])
                               for c in job["df"].columns]
        return

    # 先规则推断
    for job in jobs:
        job["profiles"] = [core.profile_column(c, job["df"][c])
                           for c in job["df"].columns]

    need_llm = (use_llm == "always") or any(
        core.needs_llm_assist(job["profiles"]) for job in jobs)
    if not need_llm:
        trace("规则推断已足够，跳过 LLM")
        return
    try:
        if not core.llm_available():
            trace("未配置 LLM_API_KEY，使用纯规则推断")
            return
    except Exception:
        return

    tables_input = []
    for job in jobs:
        df = job["df"]
        sample_rows = []
        try:
            for _, row in df.head(5).iterrows():
                rec = {}
                for col in df.columns:
                    v = row[col]
                    if core.is_blank(v):
                        rec[str(col)] = None
                    else:
                        rec[str(col)] = str(v)[:60]
                sample_rows.append(rec)
        except Exception:
            pass
        tables_input.append({
            "table_name": job["table"],
            "row_count": len(df),
            "columns": [core._build_llm_column_payload(p, df) for p in job["profiles"]],
            "sample_rows": core.mask_pii(sample_rows),
        })

    t0 = time.time()
    try:
        inference = core.llm_infer_database(tables_input)
    except Exception as e:                          # noqa: BLE001
        trace("整库 LLM 推断失败，退回规则：%s" % e)
        return
    if not inference:
        trace("整库 LLM 推断无结果，退回规则")
        return

    all_profiles = {job["table"]: job["profiles"] for job in jobs}
    try:
        all_profiles = core.apply_database_inference(all_profiles, inference)
    except Exception as e:                          # noqa: BLE001
        trace("应用 LLM 推断失败，退回规则：%s" % e)
        return
    for job in jobs:
        job["profiles"] = all_profiles[job["table"]]
    trace("整库 LLM 推断完成（%.1fs）" % (time.time() - t0))


# 契约入口：guarded 保证绝不抛异常
run = guarded(MANIFEST, _run)


def describe():
    """给 orchestrator 用：返回 manifest。"""
    return MANIFEST


def _json_default(o):
    if hasattr(o, "isoformat"):
        return o.isoformat()
    return str(o)
