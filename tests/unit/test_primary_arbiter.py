# -*- coding: utf-8 -*-
"""主表仲裁（2026-11-24）：selector.primary_override + 门控 + 解析 + 缓存。

钉死的四件事
------------
1. **override 只认候选里的表名**：仲裁层幻觉出 catalog 没有的表 → 直接丢弃，
   行为与不传完全一致（不能让一次仲裁把选表搞挂）。
2. **override 采纳后主表必须真的排第一**：候选已满（k==max_tables）时
   挤掉分数最低的普通表让位，外键目标表受保护。
3. **门控只放行"规则判不准"的题**：glossary 命中（除非维表当主表+计数问法，
   见 glossary-dim-count）/主表已是事实表/纯清单题一律 0 LLM 放行；
   只有"维表当主表 + 计数问法/分差胶着"才花钱。
4. **缓存跟着 catalog 指纹走**：catalog 改了旧判定自动失效；LLM 失败/
   ABSTAIN/幻觉表名一律退回 BM25，主链路永不因仲裁失败。
5. **候选池优先 pre_cut（2026-11-24）**：detail["tables"] 已按"当前主表"
   做过连通裁剪，主表判错时事实表早被剪光，仲裁从残池挑无米之炊；
   pre_cut 是 k 截断后、裁剪前的原始候选。pre_cut 缺失时退回 tables。
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from plugins.nl2s import selector as S            # noqa: E402
from plugins.nl2s import primary_arbiter as PA    # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
CAT = os.path.join(ROOT, "data", "catalog")
DB = "excel_import"
FLAKY_Q = "最近一个月一共有多少订单"       # 主表停在维表的翻车题


def _sel(q, **kw):
    idx = S.load_index(CAT, DB)
    if not idx:
        return None
    kw.setdefault("k", 6)
    kw.setdefault("max_tables", 6)
    return S.select_tables_detail(
        q, idx, glossary=S.load_glossary(CAT, DB),
        relations=S.load_relations(CAT, DB), **kw)


class SelectorOverrideTest(unittest.TestCase):
    """primary_override 的采纳/丢弃/让位行为（真实 catalog）。"""

    def setUp(self):
        self.base = _sel(FLAKY_Q)
        if self.base is None:
            self.skipTest("data/catalog/excel_import 不存在")
        self.order = "04_fact_order"
        self.order_in_tables = self.order in self.base["tables"]

    def test_baseline_primary_is_dim(self):
        """翻车题基线：主表应停在维表上（若已被修好，说明规则层该收紧门控）。"""
        self.assertTrue(S._is_dim(self.base["primary"]),
                        "基线主表=%s" % self.base["primary"])

    def test_override_changes_primary(self):
        d = _sel(FLAKY_Q, primary_override=self.order)
        self.assertEqual(d["primary"], self.order)
        self.assertEqual(d["tables"][0], self.order)
        self.assertEqual(d["primary_source"], "override")

    def test_override_hallucinated_name_ignored(self):
        """幻觉表名 → 与不传完全一致（这是"绝不因仲裁搞挂选表"的底线）。"""
        d = _sel(FLAKY_Q, primary_override="no_such_table_xx")
        self.assertEqual(d["tables"], self.base["tables"])
        self.assertEqual(d["primary"], self.base["primary"])
        self.assertNotEqual(d["primary_source"], "override")

    def test_override_empty_same_as_baseline(self):
        d = _sel(FLAKY_Q, primary_override="")
        self.assertEqual(d["tables"], self.base["tables"])
        self.assertEqual(d["primary"], self.base["primary"])

    def test_override_kicks_lowest_when_full(self):
        """候选已满（k==max_tables）时 override 仍必须排第一，普通表让位。"""
        d = _sel(FLAKY_Q, k=6, max_tables=6, primary_override=self.order)
        self.assertEqual(d["primary"], self.order)
        self.assertEqual(d["tables"][0], self.order)
        self.assertLessEqual(len(d["tables"]), 6)
        # 外键目标表不允许被挤掉（JOIN 链必需）
        for t in S.parent_tables(S.load_relations(CAT, DB)):
            if t in self.base["tables"] and t != self.order:
                self.assertIn(t, d["tables"], "外键表 %s 被挤掉" % t)

    def test_normal_question_has_no_override_source(self):
        d = _sel("退款金额最多的订单")
        self.assertIn(d["primary_source"], ("hint", "bm25"))

    def test_return_shape_has_primary_source(self):
        d = _sel("各城市的订单数")
        self.assertIn(d["primary_source"], ("override", "hint", "bm25"))


class GateTest(unittest.TestCase):
    """不确定门：判得准的题 0 LLM 放行，判不准的才触发。"""

    @staticmethod
    def _detail(primary, scores, glossary=None):
        tables = [k for k, _ in sorted(scores.items(), key=lambda kv: -kv[1])]
        return {"tables": tables, "primary": primary,
                "glossary": glossary or [], "scores": scores}

    def test_count_on_dim_fires(self):
        d = self._detail("01_dim_category",
                         {"01_dim_category": 6.91, "04_fact_order": 3.60})
        ok, why = PA.needs_arbitration(d, FLAKY_Q)
        self.assertTrue(ok)
        self.assertEqual(why, "count-on-dim")

    def test_glossary_dim_count_fires(self):
        """术语命中 + 维表主表 + 计数问法 → 仍要仲裁（2026-11-24 新语义）。

        术语只证明"联想小新是商品"，证明不了"买了多少台"要数的是销量——
        维表上没有销量可数，主体得重新判。
        """
        d = self._detail("01_dim_category",
                         {"01_dim_category": 6.91, "04_fact_order": 3.60},
                         glossary=[{"term": "iphone", "tables": ["03_dim_product"]}])
        ok, why = PA.needs_arbitration(d, FLAKY_Q)
        self.assertTrue(ok)
        self.assertEqual(why, "glossary-dim-count")

    def test_glossary_hit_fact_primary_never_fires(self):
        """术语命中 + 主表已是事实表 → 放行（事实表主体几乎不会错）。"""
        d = self._detail("08_fact_refund",
                         {"08_fact_refund": 16.1, "04_fact_order": 3.0},
                         glossary=[{"term": "退款", "tables": ["08_fact_refund"]}])
        ok, why = PA.needs_arbitration(d, "退款金额最多的订单")
        self.assertFalse(ok)
        self.assertEqual(why, "glossary-hit")

    def test_glossary_hit_list_question_never_fires(self):
        """术语命中 + 清单问法 → 放行（主体就是维表花名册，无歧义）。"""
        d = self._detail("03_dim_product",
                         {"03_dim_product": 9.0, "04_fact_order": 2.0},
                         glossary=[{"term": "商品", "tables": ["03_dim_product"]}])
        ok, why = PA.needs_arbitration(d, "商品清单有哪些")
        self.assertFalse(ok)
        self.assertEqual(why, "glossary-hit")

    def test_fact_primary_never_fires(self):
        d = self._detail("08_fact_refund",
                         {"08_fact_refund": 16.1, "04_fact_order": 3.0})
        ok, why = PA.needs_arbitration(d, "退款金额最多的订单")
        self.assertFalse(ok)
        self.assertEqual(why, "primary-is-fact")

    def test_list_question_never_fires(self):
        d = self._detail("02_dim_customer",
                         {"02_dim_customer": 8.0, "04_fact_order": 2.0})
        ok, why = PA.needs_arbitration(d, "金卡客户名单有哪些")
        self.assertFalse(ok)
        self.assertEqual(why, "dim-list")

    def test_close_race_fires(self):
        d = self._detail("01_dim_category",
                         {"01_dim_category": 1.00, "04_fact_order": 0.90})
        ok, why = PA.needs_arbitration(d, "按分类看看销售情况")
        self.assertTrue(ok)
        self.assertEqual(why, "close-race")

    def test_empty_tables_never_fires(self):
        ok, why = PA.needs_arbitration({"tables": []}, FLAKY_Q)
        self.assertFalse(ok)
        self.assertEqual(why, "no-tables")


class CandidatePoolTest(unittest.TestCase):
    """仲裁候选池：优先 pre_cut（裁剪前），缺失时退回 tables。"""

    def test_prefers_pre_cut(self):
        """主表判成维表时 tables 被裁光，04 只在 pre_cut 里——池必须含它。"""
        d = {"tables": ["03_dim_product", "01_dim_category"],      # 裁剪后残池
             "pre_cut": ["03_dim_product", "01_dim_category", "04_fact_order",
                         "10_fact_order_status_log", "08_fact_refund"],
             "primary": "03_dim_product", "glossary": [], "scores": {}}
        pool = PA._candidate_pool(d)
        self.assertIn("04_fact_order", pool)
        self.assertEqual(pool[0], "03_dim_product")   # pre_cut 自带排序

    def test_fallback_to_tables(self):
        """旧调用方没传 pre_cut → 退回 tables（向后兼容）。"""
        d = {"tables": ["04_fact_order", "01_dim_category"]}
        self.assertEqual(PA._candidate_pool(d),
                         ["04_fact_order", "01_dim_category"])

    def test_empty_pool(self):
        self.assertEqual(PA._candidate_pool({}), [])
        self.assertEqual(PA._candidate_pool(None), [])

    def test_arbitrate_uses_pre_cut_pool(self):
        """端到端：detail 带 pre_cut 时，幻觉校验按 pre_cut 范围执行。"""
        import tempfile, shutil, json as _json
        tmp = tempfile.mkdtemp(prefix="arbiter_pool_ut_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cat = os.path.join(tmp, "catalog", "shopdb")
        os.makedirs(cat)
        idx = {"tables": [{"name": "04_fact_order", "zh_desc": "订单流水",
                           "keywords": ["order"]}]}
        with open(os.path.join(cat, "_index.json"), "w", encoding="utf-8") as f:
            _json.dump(idx, f, ensure_ascii=False)
        detail = {"tables": ["03_dim_product", "01_dim_category"],   # 裁后残池
                  "pre_cut": ["03_dim_product", "01_dim_category",
                              "04_fact_order"],
                  "primary": "03_dim_product", "glossary": [],
                  "scores": {"03_dim_product": 9.0}}
        with mock.patch.object(PA.dbmod, "call_llm",
                               return_value='{"primary": "04_fact_order"}'):
            info = PA.arbitrate("最近一个月一共有多少订单", "shopdb",
                                os.path.dirname(os.path.dirname(cat)),
                                idx, detail,
                                cache_dir=os.path.join(tmp, "cache"))
        self.assertTrue(info["fired"])
        self.assertEqual(info["primary"], "04_fact_order",
                         "04 只在 pre_cut 里，若池退回 tables 此断言必失败")


class ParseReplyTest(unittest.TestCase):
    """仲裁回复解析：只认候选表名，其余一律 None（退回 BM25）。"""

    CAND = ["01_dim_category", "04_fact_order", "08_fact_refund"]

    def test_plain_json(self):
        self.assertEqual(
            PA.parse_reply('{"primary": "04_fact_order", "reason": "x"}',
                           self.CAND), "04_fact_order")

    def test_fenced_json(self):
        s = "```json\n{\"primary\": \"04_fact_order\"}\n```"
        self.assertEqual(PA.parse_reply(s, self.CAND), "04_fact_order")

    def test_with_chatty_prefix(self):
        s = '好的，判断如下：{"primary": "08_fact_refund", "reason": "退款金额"}'
        self.assertEqual(PA.parse_reply(s, self.CAND), "08_fact_refund")

    def test_abstain(self):
        self.assertIsNone(PA.parse_reply('{"primary": "ABSTAIN"}', self.CAND))

    def test_hallucinated_table(self):
        self.assertIsNone(
            PA.parse_reply('{"primary": "99_fact_magic"}', self.CAND))

    def test_garbage(self):
        self.assertIsNone(PA.parse_reply("我觉得应该用订单表", self.CAND))
        self.assertIsNone(PA.parse_reply("", self.CAND))


class ArbiterE2ETest(unittest.TestCase):
    """端到端（mock LLM）：门控→调用→缓存→指纹失效→失败退回。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arbiter_ut_")
        self.cat = os.path.join(self.tmp, "catalog")
        self.dbdir = os.path.join(self.cat, "shopdb")
        os.makedirs(self.dbdir)
        idx = {"tables": [
            {"name": "01_dim_category", "zh_desc": "商品分类字典",
             "keywords": ["category"]},
            {"name": "04_fact_order", "zh_desc": "订单流水，每笔订单一行",
             "keywords": ["order", "amount"]},
        ]}
        with open(os.path.join(self.dbdir, "_index.json"), "w",
                  encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False)
        self.index = json.loads(json.dumps(idx))
        self.detail = {"tables": ["01_dim_category", "04_fact_order"],
                       "primary": "01_dim_category", "glossary": [],
                       "scores": {"01_dim_category": 6.91,
                                  "04_fact_order": 3.60}}
        self.good_reply = '{"primary": "04_fact_order", "reason": "订单记录"}'

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _arb(self, reply=None, side_effect=None, q=FLAKY_Q):
        p = mock.patch.object(PA.dbmod, "call_llm",
                              return_value=reply, side_effect=side_effect)
        mocked = p.start()
        self.addCleanup(p.stop)
        info = PA.arbitrate(q, "shopdb", self.cat, self.index, self.detail)
        return info, mocked

    def test_fire_and_apply(self):
        info, mocked = self._arb(self.good_reply)
        self.assertTrue(info["fired"])
        self.assertEqual(info["gate"], "count-on-dim")
        self.assertEqual(info["primary"], "04_fact_order")
        self.assertEqual(mocked.call_count, 1)
        # 应用 override 后主表变化
        d = S.select_tables_detail(FLAKY_Q, self.index,
                                   primary_override=info["primary"])
        self.assertEqual(d["primary"], "04_fact_order")
        self.assertEqual(d["primary_source"], "override")

    def test_cache_hit_skips_llm(self):
        info1, mocked1 = self._arb(self.good_reply)
        self.assertEqual(mocked1.call_count, 1, "首判必须真的调过 LLM")
        self.assertFalse(info1["cached"], "首判不可能命中缓存")
        self.assertTrue(info1["cache_saved"], "首判结果应写入缓存")
        info2, mocked2 = self._arb(self.good_reply)
        self.assertTrue(info2["cached"], "第二次应命中缓存")
        self.assertEqual(mocked2.call_count, 0, "缓存命中不应再调 LLM")
        self.assertEqual(info2["primary"], "04_fact_order")

    def test_fingerprint_invalidates_cache(self):
        self._arb(self.good_reply)
        p = os.path.join(self.dbdir, "_index.json")
        st = os.stat(p)
        os.utime(p, (st.st_atime, st.st_mtime + 10))   # catalog 变了
        info, mocked = self._arb(self.good_reply)
        self.assertFalse(info["cached"], "指纹变了旧缓存必须失效")
        self.assertEqual(mocked.call_count, 1, "指纹变了必须重判")

    def test_llm_failure_falls_back(self):
        info, mocked = self._arb(side_effect=RuntimeError("网络断了"))
        self.assertTrue(info["fired"])
        self.assertIsNone(info["primary"])
        self.assertIn("RuntimeError", info.get("error", ""))
        # 主链路行为 = 不传 override，绝不能抛异常
        d = S.select_tables_detail(FLAKY_Q, self.index)
        self.assertTrue(d["tables"])

    def test_hallucination_falls_back(self):
        info, _ = self._arb('{"primary": "99_fact_magic"}')
        self.assertTrue(info["fired"])
        self.assertIsNone(info["primary"])

    def test_abstain_falls_back(self):
        info, _ = self._arb('{"primary": "ABSTAIN", "reason": "说不清"}')
        self.assertTrue(info["fired"])
        self.assertIsNone(info["primary"])

    def test_gate_pass_does_not_call_llm(self):
        """主表已是事实表 → 不触发，一次 LLM 都不调。"""
        d = dict(self.detail)
        d["primary"] = "04_fact_order"
        d["tables"] = ["04_fact_order", "01_dim_category"]
        p = mock.patch.object(PA.dbmod, "call_llm", return_value=self.good_reply)
        mocked = p.start()
        self.addCleanup(p.stop)
        info = PA.arbitrate("退款金额最多的订单", "shopdb", self.cat,
                            self.index, d)
        self.assertFalse(info["fired"])
        self.assertEqual(mocked.call_count, 0, "门控放行不得调 LLM")

    def test_prompt_pool_matches_parse_pool(self):
        """prompt 展示范围必须 = parse_reply 校验范围（2026-11-24 bug）。

        旧实现 build_messages 默认 6、arbitrate 用 8：池 ≥7 张时模型看不到
        第 7/8 张，却能通过校验"幻觉"出它们——用 8 张池验证现在全可见。
        """
        names = ["%02d_fact_x" % i for i in range(8)]
        d = {"tables": names[:2], "pre_cut": names,
             "primary": names[0], "glossary": [], "scores": {}}
        idx = {"tables": [{"name": n, "zh_desc": "表" + str(i)}
                          for i, n in enumerate(names)]}
        body = PA.build_messages("问", idx, d)[-1]["content"]
        pool = PA._candidate_pool(d)
        for n in pool:
            self.assertIn(n, body, "%s 在校验池却不在 prompt 里" % n)
        self.assertEqual(len(pool), len(names))

    def test_cache_version_bumped_for_pool_change(self):
        """候选池逻辑变了缓存必须失效（版本 > 旧值 1）。"""
        self.assertGreater(PA.CACHE_VERSION, 1,
                           "池从 tables 改 pre_cut 后没升版本 → 旧判定一直命中")

    def test_prompt_lists_candidates(self):
        msgs = PA.build_messages(FLAKY_Q, self.index, self.detail)
        body = msgs[-1]["content"]
        self.assertIn("01_dim_category", body)
        self.assertIn("04_fact_order", body)
        self.assertIn("订单流水", body)


class EnabledTest(unittest.TestCase):
    """开关：降级模式强制关；NL2S_PRIMARY_ARBITER=0 关。"""

    def test_default_on(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLATFORM_DEGRADED", None)
            os.environ.pop("NL2S_PRIMARY_ARBITER", None)
            self.assertTrue(PA.enabled())

    def test_env_off(self):
        with mock.patch.dict(os.environ, {"NL2S_PRIMARY_ARBITER": "0"}):
            self.assertFalse(PA.enabled())

    def test_degraded_forces_off(self):
        env = {"NL2S_PRIMARY_ARBITER": "1", "PLATFORM_DEGRADED": "1"}
        with mock.patch.dict(os.environ, env):
            self.assertFalse(PA.enabled())


if __name__ == "__main__":
    unittest.main(verbosity=2)
