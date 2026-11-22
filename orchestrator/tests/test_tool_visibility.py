# -*- coding: utf-8 -*-
"""哪些插件该让模型看见。

背景：e2s 的 path 必须指向 data/uploads 下的真实文件，用户在对话里给不出来。
把 e2s 留在 tools 里只有两个后果：白占 token 预算、模型偶尔编一个不存在的路径。
但页面（platform_app 的导入功能）是**按名字直连** dispatch 的，不走模型，
所以「不暴露给模型」不能等于「插件不可用」——这两件事必须分开验证。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from orchestrator import main as orch  # noqa: E402
from orchestrator import paths, registry, router  # noqa: E402


class ToolVisibilityTest(unittest.TestCase):
    def setUp(self):
        self.all = orch._scan_plugins(paths.PLUGINS_ROOT)[0]

    def test_e2s_is_marked_page_only(self):
        self.assertIn("e2s", self.all, self.all.keys())
        self.assertIs(self.all["e2s"].get("expose_to_llm"), False)

    def test_filter_removes_only_marked(self):
        kept = orch.llm_manifests(self.all)
        self.assertNotIn("e2s", kept)
        for name in ("nl2s", "dml", "kb"):
            self.assertIn(name, kept, "误伤了 %s" % name)

    def test_tools_do_not_leak_e2s(self):
        tools, _info = router.build_tools(orch.llm_manifests(self.all))
        names = [t.get("function", {}).get("name") for t in tools]
        self.assertNotIn("e2s", names, names)
        self.assertIn("nl2s", names, names)

    def test_plugin_still_dispatchable_by_name(self):
        """不暴露给模型 ≠ 不能用：页面导入就是靠这个直连的。"""
        rec = orch._find_record(paths.PLUGINS_ROOT, "e2s")
        self.assertIsNotNone(rec, "e2s 记录没了，页面导入会直接 503")
        self.assertTrue(getattr(rec, "ok", False), "e2s 插件本身加载失败")

    def test_empty_manifests_is_safe(self):
        self.assertEqual(orch.llm_manifests({}), {})
        self.assertEqual(orch.llm_manifests(None), {})


class ParamVisibilityTest(unittest.TestCase):
    """参数级的「不暴露」：危险开关不能交给模型填。

    e2s.overwrite 会 DROP 重建受保护表（03_dim_product 同时被 stock-flow 用），
    让模型自己猜这个开关等于把不可逆操作交给概率。它必须：
      - 不出现在 tool schema 里（模型看不到就不会填）；
      - 但插件侧照样认（页面/CLI 显式传 true 仍能覆盖）。
    """

    def setUp(self):
        self.all = orch._scan_plugins(paths.PLUGINS_ROOT)[0]

    def test_dangerous_param_hidden_from_schema(self):
        tools, _info = router.build_tools(self.all)
        e2s = [t for t in tools if t["function"]["name"] == "e2s"]
        self.assertTrue(e2s, "e2s 应该还在 build_tools 结果里（隐藏是上层做的）")
        props = e2s[0]["function"]["parameters"]["properties"]
        self.assertNotIn("overwrite", props,
                         "overwrite 是危险开关，不能让模型填")
        for need in ("path", "db"):
            self.assertIn(need, props)

    def test_hidden_param_still_accepted_by_plugin(self):
        """契约校验不看 expose_to_llm：运维/页面仍能显式传。"""
        from pluginlib import validate
        m = self.all["e2s"]
        clean, err = validate.validate_params(m, {"path": "a.csv", "db": "d",
                                                  "overwrite": True})
        self.assertIsNone(err, err)
        self.assertTrue(clean.get("overwrite"))

    def test_visibility_does_not_inflate_budget(self):
        """带隐藏参数也要落在预算内，且档位不能掉到 name_only。"""
        tools, info = router.build_tools(self.all)
        self.assertTrue(info["within_budget"], info)
        self.assertNotEqual(info["tier"], "name_only",
                            "档位掉到 name_only 意味着所有工具描述都空了")
        self.assertTrue(all(t["function"]["description"] for t in tools))


if __name__ == "__main__":
    unittest.main(verbosity=2)
