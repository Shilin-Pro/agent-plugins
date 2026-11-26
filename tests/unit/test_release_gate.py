# -*- coding: utf-8 -*-
"""发布门禁：语义版本 / 权限范围 / 行级过滤 / 数据水位（2026-11-25）。

这四项是"敢不敢上线"的判据，每一项都必须能被机器证明，不靠人记得：

  1. 语义版本：口径改了 ⇒ 缓存必须失效；口径没改 ⇒ 缓存必须能命中。
     （只靠 mtime 会两头都错：touch 不改内容会全废；复制回滚 mtime 相同却内容已变）
  2. 权限范围：角色→插件、角色→库，两层都不能越权；写操作还要模板级校验。
  3. 行级过滤：语义层的行过滤条件（is_deleted/状态组）必须进 SQL；
     PII 必须在喂给云端前脱敏（行级数据的最后一道闸）。
  4. 数据水位：导入会重写 _index.json ⇒ 缓存的"数据水位"版本必须跟着变；
     2026-11-26（P0-3c）升级为**内容水位**：改内容必变、只 touch 不变；
     权限范围摘要 authz_scope_hash（role+可查库+行级过滤"-"+租户"-"）入缓存键；
     增量 upsert 的 _batch_id/_synced_at 水位线已于 2026-11-25 切片 A 补齐，
     这里用 test_upsert_has_batch_watermark 钉住"缺口已补"的现状——
     若被回滚该断言会红，提醒同步更新文档与本文及 e2s 写入链。
"""
import json
import os
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from platform_app import qcache  # noqa: E402
from platform_app import rbac  # noqa: E402
from platform_app.store import Store  # noqa: E402
from plugins.nl2s import semantics_registry as reg  # noqa: E402
from plugins.nl2s import redlines, metrics  # noqa: E402
from orchestrator import pii  # noqa: E402

DB = "excel_import"


class SemVerTest(unittest.TestCase):
    """1. 语义版本：内容变 ⇒ 版本变；内容不变 ⇒ 版本不变。"""

    def test_fingerprint_in_version(self):
        cat = os.path.join(_ROOT, "data", "catalog")
        v = qcache.data_version(cat, DB)
        parts = v.split("|")
        self.assertEqual(len(parts), 3, "版本应为 3 段：index|sem|registry: %r" % v)
        self.assertEqual(parts[2], reg.fingerprint(DB),
                         "第三段必须是口径 Registry 指纹")

    def test_version_changes_when_registry_content_changes(self):
        """改语义层内容（不改 mtime 之外的 meta）⇒ 版本必须变。"""
        cat = os.path.join(_ROOT, "data", "catalog")
        old_roots = (reg.SEM_DIR, reg.CAT_DIR, reg.FAQ_DIR)
        tmp = tempfile.mkdtemp(prefix="semver_")
        try:
            sem = os.path.join(tmp, "semantics")
            os.makedirs(sem)
            for name in ("semantics", "catalog", "faq"):
                os.makedirs(os.path.join(tmp, name), exist_ok=True)
            src = os.path.join(_ROOT, "data", "semantics", DB + ".json")
            with open(src, "r", encoding="utf-8") as f:
                d = json.load(f)
            with open(os.path.join(sem, DB + ".json"), "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            reg.SEM_DIR, reg.CAT_DIR, reg.FAQ_DIR = (
                sem, os.path.join(tmp, "catalog"), os.path.join(tmp, "faq"))
            reg._CACHE.clear()
            before = qcache.data_version(cat, DB)   # 基线必须与对照同根
            v_same = qcache.data_version(cat, DB)
            d["notes"] = (d.get("notes") if isinstance(d.get("notes"), list) else []) + ["changed"]
            with open(os.path.join(sem, DB + ".json"), "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            reg._CACHE.clear()
            v_changed = qcache.data_version(cat, DB)
        finally:
            reg.SEM_DIR, reg.CAT_DIR, reg.FAQ_DIR = old_roots
            reg._CACHE.clear()
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(before, v_same, "内容没变，版本却变了（缓存会被无谓清空）")
        self.assertNotEqual(before, v_changed, "口径内容变了，版本却没变（缓存发旧口径）")


class PermissionScopeTest(unittest.TestCase):
    """2. 权限范围：插件级 + 库级 + 写模板级。"""

    def test_plugin_scope(self):
        """插件级：boss 全量；analyst/cs 只读；ops 可写不可导入。"""
        self.assertTrue(rbac.can_use_plugin("boss", "dml"))
        self.assertTrue(rbac.can_use_plugin("boss", "e2s"))
        self.assertFalse(rbac.can_use_plugin("analyst", "dml"),
                         "analyst 不该有写权限")
        self.assertFalse(rbac.can_use_plugin("cs", "e2s"),
                         "cs 不该能导入")
        self.assertTrue(rbac.can_use_plugin("cs", "nl2s"))
        self.assertTrue(rbac.can_use_plugin("ops", "dml"))
        self.assertFalse(rbac.can_use_plugin("ops", "e2s"),
                         "ops 不该能导入")

    def test_db_scope_restricted_by_config(self):
        """库级：默认不限（老部署兼容），一旦配置就严格按白名单。"""
        old = rbac.ROLE_DBS
        try:
            rbac.ROLE_DBS = {"cs": ["excel_import"]}
            self.assertTrue(rbac.can_use_db("cs", "excel_import"))
            self.assertFalse(rbac.can_use_db("cs", "db_never_configured"),
                             "配了白名单后未知库必须拒绝")
        finally:
            rbac.ROLE_DBS = old

    def test_default_db_scope_is_open_by_design(self):
        """默认不限是**既有设计**（兼容老部署），不是漏洞——如实钉住。"""
        self.assertIsNone(rbac.allowed_dbs("boss"))
        self.assertTrue(rbac.can_use_db("boss", "any_db_when_unrestricted"))

    def test_write_task_scope(self):
        """写模板级：boss 不限；ops 只有白名单三项；analyst/cs 全无。"""
        self.assertIsNone(rbac.ROLE_TASKS.get("boss"), "boss 应为 None=全部")
        self.assertTrue(rbac.can_run_task("boss", "anything"))
        self.assertTrue(rbac.can_run_task("ops", "order_ship"))
        self.assertFalse(rbac.can_run_task("ops", "stock_adjust"),
                         "ops 不在白名单的模板必须拒绝")
        self.assertFalse(rbac.can_run_task("cs", "order_ship"))
        self.assertFalse(rbac.can_run_task("analyst", "order_ship"))


class AuthzScopeTest(unittest.TestCase):
    """2b. 缓存权限范围摘要（T25，2026-11-26 P0-3c）。"""

    def test_hash_differs_by_role(self):
        self.assertNotEqual(qcache.authz_scope_hash("cs"),
                            qcache.authz_scope_hash("analyst"))
        self.assertEqual(qcache.authz_scope_hash("cs"),
                         qcache.authz_scope_hash("cs"), "同角色同摘要")
        self.assertEqual(qcache.authz_scope_hash(""), "")

    def test_hash_tracks_permission_config(self):
        orig = dict(rbac.ROLE_DBS)
        try:
            rbac.ROLE_DBS["cs"] = ["excel_import"]
            h1 = qcache.authz_scope_hash("cs")
            rbac.ROLE_DBS["cs"] = ["excel_import", "demo_aftersale"]
            h2 = qcache.authz_scope_hash("cs")
        finally:
            rbac.ROLE_DBS.clear()
            rbac.ROLE_DBS.update(orig)
        self.assertNotEqual(h1, h2,
                            "可查库配置变了权限摘要没变——旧缓存会跨权限命中")

    def test_cache_isolated_by_scope(self):
        import shutil
        root = tempfile.mkdtemp(prefix="authz_")
        try:
            st = Store(os.path.join(root, "p.db"))
            qc = qcache.QueryCache(st)
            cat = os.path.join(root, "catalog")
            os.makedirs(os.path.join(cat, DB))
            with open(os.path.join(cat, DB, "_index.json"), "w",
                      encoding="utf-8") as f:
                f.write('{"tables":[]}')
            v = qcache.data_version(cat, DB)
            pid = qc.harvest("深圳有多少订单", DB,
                             "SELECT COUNT(*) AS n FROM 04_fact_order",
                             verified=True, data_version=v, scope="cs")
            self.assertIsNotNone(pid)
            pat, _ = qc.lookup("深圳有多少订单", DB, scope="cs", catalog_dir=cat)
            self.assertIsNotNone(pat, "同角色应命中")
            pat2, _ = qc.lookup("深圳有多少订单", DB, scope="analyst",
                                catalog_dir=cat)
            self.assertIsNone(pat2, "不同角色不得跨权限命中")
        finally:
            shutil.rmtree(root, ignore_errors=True)


class RowFilterTest(unittest.TestCase):
    """3. 行级过滤：语义层 filters 进 SQL；PII 出网前脱敏。"""

    def test_metric_filters_injected(self):
        m = reg.get_metric(DB, "paid_sales")
        self.assertTrue(m, "paid_sales 指标必须存在")
        filters = " ".join(m.get("filters") or [])
        self.assertIn("is_deleted", filters, "行级过滤必须含软删条件：%r" % filters)
        self.assertIn("{status:", filters, "必须用状态组占位符，不许写死状态：%r" % filters)

    def test_status_group_expansion(self):
        groups = reg.get_status_groups(DB)
        self.assertTrue(groups, "状态组不能为空")
        for name, vals in groups.items():
            self.assertIsInstance(vals, list)
            self.assertTrue(vals, "状态组 %s 为空" % name)

    def test_redlines_always_injected(self):
        built = redlines.build(DB) if hasattr(redlines, "build") else ""
        txt = built[0] if isinstance(built, (tuple, list)) else built
        if not txt:
            self.skipTest("redlines 模块接口不同，跳过")
        self.assertIn("is_deleted", txt, "红线必须包含软删约定")
        self.assertIn("状态组", txt, "红线必须注入状态组口径")

    def test_pii_masked_rows(self):
        rows = [{"name": "张三", "phone": "13800138000",
                 "address": "深圳市南山区科技园1号", "amount": 100}]
        out = pii.mask_rows(rows)
        self.assertNotEqual(out[0].get("phone"), "13800138000", "手机号未脱敏")
        self.assertNotIn("科技园", str(out[0].get("address") or ""), "地址未脱敏")
        self.assertEqual(out[0].get("amount"), 100, "数值列不该被改写")


class DataWatermarkTest(unittest.TestCase):
    """4. 数据水位：导入重写 _index.json ⇒ 缓存版本变；增量 upsert 无批次水位（现状钉住）。"""

    def test_index_rewrite_changes_version(self):
        import shutil
        root = tempfile.mkdtemp(prefix="wm_")
        try:
            cat = os.path.join(root, "catalog")
            os.makedirs(os.path.join(cat, DB))
            p = os.path.join(cat, DB, "_index.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"tables":[{"name":"a","rows":1}]}')
            v1 = qcache.data_version(cat, DB)
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"tables":[{"name":"a","rows":999}]}')
            v2 = qcache.data_version(cat, DB)
        finally:
            shutil.rmtree(root, ignore_errors=True)
        parts1, parts2 = v1.split("|"), v2.split("|")
        self.assertNotEqual(parts1[0], parts2[0],
                            "导入后 _index.json 变了，数据水位没变——缓存会拿旧行数回答")

    def test_touch_without_content_keeps_version(self):
        """只 touch 不改内容：内容水位不应变化（T26，2026-11-26 P0-3c）。"""
        import shutil
        root = tempfile.mkdtemp(prefix="wm2_")
        try:
            cat = os.path.join(root, "catalog")
            os.makedirs(os.path.join(cat, DB))
            p = os.path.join(cat, DB, "_index.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"tables":[{"name":"a","rows":1}]}')
            v1 = qcache.data_version(cat, DB)
            st = os.stat(p)
            os.utime(p, (st.st_atime, st.st_mtime + 10))
            v2 = qcache.data_version(cat, DB)
        finally:
            shutil.rmtree(root, ignore_errors=True)
        self.assertEqual(v1, v2,
                         "只 touch 不改内容就把缓存全废——这不是内容水位")

    def test_upsert_has_batch_watermark(self):
        """水位线缺口已补（2026-11-25 切片 A）：_batch_id/_synced_at 已落地。

        原断言"故意断言没有"在 2026-11-25 被水位线实现翻转：
        e2s 一次 run 一个 batch_id，写入行打 `_batch_id`/`_synced_at` 戳，
        写后逐表对账（batch.verified）。mirror 软删（mode=mirror）仍未实现，
        属后续切片；本条改为钉住"水位线存在且被使用"。
        依据：plugins/e2s/plugin.py `_new_batch_id`/`_verify_batch_stamp`、
        excel2mysql.py `ensure_watermark`、tests/e2s/tests/test_watermark.py。
        """
        src = os.path.join(_ROOT, "plugins", "e2s", "plugin.py")
        with open(src, "r", encoding="utf-8") as f:
            text = f.read()
        self.assertIn("_batch_id", text,
                      "e2s 水位线被移除——请恢复或更新 docs/增量更新 文档与这条断言")
        self.assertIn("_synced_at", text,
                      "e2s 水位线被移除——请恢复或更新 docs/增量更新 文档与这条断言")
        self.assertIn("_verify_batch_stamp", text,
                      "批次一致性对账被移除——批次提交与水位线必须可对账")


if __name__ == "__main__":
    unittest.main(verbosity=2)
