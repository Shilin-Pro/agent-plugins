# -*- coding: utf-8 -*-
"""返回信封：两个插件必须一致的成功/失败结构。"""
import time

ERRORS = {
    "BAD_PARAMS": "参数缺失或类型不对",
    "FILE_NOT_FOUND": "文件不存在",
    "UNSUPPORTED_FORMAT": "不支持的文件格式",
    "PATH_NOT_ALLOWED": "路径不在允许导入的目录内",
    "PARSE_FAILED": "解析不出表头或没有有效行",
    "DB_UNAVAILABLE": "连不上数据库",
    "TABLE_NOT_FOUND": "表不存在",
    # e2s 保护表：目标表被其它子系统（stock-flow）拥有，DROP 重建会抹掉其状态
    "TABLE_PROTECTED": "目标表受保护，拒绝覆盖重建",
    # e2s 增量更新（mode=upsert）：结构变更/无业务主键必须拒绝，
    # 不能降级成 partial 成功让用户以为数据更新了（2026-11-24）
    "SCHEMA_MISMATCH": "增量更新被拒：文件结构与现有表不一致，请用全量覆盖",
    "NO_BUSINESS_KEY": "增量更新被拒：推断不出业务主键",
    "SQL_UNSAFE": "生成的不是单条 SELECT",
    "SQL_FAILED": "SQL 执行报错",
    "NO_SCHEMA_FOUND": "检索不到相关表",
    "TIMEOUT": "执行超时",
    "BUSY": "并发已满，请稍后重试",
    "LLM_UNAVAILABLE": "AI 服务不可用（熔断或未配置）",
    "KB_UNAVAILABLE": "知识库不可用（向量服务或存储异常）",
    "PLUGIN_UNAVAILABLE": "插件当前不可用",
    "UNKNOWN_TOOL": "模型选择了不存在的工具",
    "PREVIEW_FAILED": "写操作预演失败",
    # 写操作相关（dml 用）
    "TEMPLATE_UNSAFE": "模板 SQL 不合格，拒绝执行",
    "AFFECTED_MISMATCH": "影响行数与预期不符，已回滚",
    "CONFIRM_REQUIRED": "该操作需要人工确认",
    "INTERNAL": "内部错误",
}


def ok(data, plugin="", version="1.0.0", elapsed_ms=0, **meta):
    m = {"elapsed_ms": elapsed_ms, "plugin": plugin, "version": version}
    m.update(meta)
    return {"ok": True, "data": data, "meta": m}


def fail(code, message, hint="", plugin="", version="1.0.0", elapsed_ms=0, **meta):
    """生成失败信封。

    未注册的错误码**保留原值**，只在内置说明里标成未知。
    之前这里是 `code = "INTERNAL"` 静默改写，导致 dml 的 AFFECTED_MISMATCH
    被吞成 INTERNAL，前端和调用方完全看不出真实原因（实测踩过）。
    错误码是接口契约的一部分，不能被无声替换。
    """
    code = str(code or "INTERNAL")
    default_hint = ERRORS.get(code)
    if default_hint is None:
        default_hint = "未登记的错误码（%s）" % code
    m = {"elapsed_ms": elapsed_ms, "plugin": plugin, "version": version}
    m.update(meta)
    return {"ok": False,
            "error": {"code": code, "message": str(message),
                      "hint": hint or default_hint},
            "meta": m}


class timed(object):
    """with timed() as t: ... ; t.ms 取耗时（毫秒）。"""

    def __enter__(self):
        self._t0 = time.time()
        self.ms = 0
        return self

    def __exit__(self, *exc):
        self.ms = int((time.time() - self._t0) * 1000)
        return False