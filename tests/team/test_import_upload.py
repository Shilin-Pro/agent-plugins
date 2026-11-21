# -*- coding: utf-8 -*-
"""Excel 导入：上传 → 预检 → 确认导入，整条链路走真实 HTTP。

为什么要在 HTTP 层测而不是只测函数
--------------------------------
这条链路有三处只有真跑才暴露的问题：
  1. 上传走原始字节、不走 JSON——`_body()` 的 2MB/JSON 限制如果没绕开，
     前端永远传不上来（这是最容易回归的地方）；
  2. 预检（inspect）绝对不能写库，只有 commit 才写；
  3. 路径是从前端回传的，必须被限制在 data/uploads 内。

覆盖：boss 能导入并能在 /api/dbs 看到新库；cs 不能碰导入接口；
上传 .sh 被拒；预检阶段库里还没有这张表。
"""
import json
import os
import random
import shutil
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request

from tests.team.helpers import env, http, serve

TEST_PWD = "TeamAcceptance!2026"


def _raw_post(url, data, headers, timeout=300):
    """发原始字节（helpers.http 只发 JSON，传不了文件）。"""
    h = dict(headers or {})
    h["Content-Type"] = "application/octet-stream"
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8", "replace"))


class ImportUploadTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from platform_app import auth, qcache, server, store as storemod

        cls.server = server
        cls.tmp = tempfile.mkdtemp(prefix="team_import_")
        cls._env = env(PLATFORM_DEFAULT_PASSWORD=TEST_PWD,
                       KB_DB_PATH=os.path.join(cls.tmp, "kb.sqlite"),
                       PLATFORM_MAX_UPLOAD_MB="20")
        cls._env.__enter__()

        cls.store = storemod.Store(os.path.join(cls.tmp, "platform.db"))
        cls._orig = {"STORE": server.STORE, "CACHE": server.CACHE,
                     "GATE": server.GATE, "LOGIN": server.LOGIN}
        server.STORE = cls.store
        server.CACHE = qcache.QueryCache(cls.store)
        server.GATE = server.gatemod.Gate()
        server.LOGIN = auth.LoginThrottle()

        cls.srv = server.BoundedHTTPServer(("127.0.0.1", 0), server.Handler)
        cls._serve = serve(cls.srv)
        cls.base = cls._serve.__enter__()
        # 随机库名：不覆盖任何已有库，测试结束直接 DROP
        cls.db = "zz_t_import_%d" % random.randint(100000, 999999)
        # 第二个库专门验证「再导一张表不要冲掉已有索引」
        cls.db2 = cls.db + "_b"
        cls.uploads = []          # 本类上传产生的目录，结束时删掉

    @classmethod
    def tearDownClass(cls):
        try:
            cls._drop_db(cls.db)
            cls._drop_db(cls.db2)
            for d in set(cls.uploads):
                shutil.rmtree(d, ignore_errors=True)
            # catalog 目录也要清：e2s 导入会写 data/catalog/<db>/，
            # 只 drop 库不删目录会留下一堆 zz_* 目录污染 git status。
            for db in (cls.db, cls.db2):
                shutil.rmtree(os.path.join(cls._catalog_root(), db),
                              ignore_errors=True)
        finally:
            cls._serve.__exit__(None, None, None)
            for k, v in cls._orig.items():
                setattr(cls.server, k, v)
            cls.store.close()
            cls._env.__exit__(None, None, None)
            shutil.rmtree(cls.tmp, ignore_errors=True)

    @staticmethod
    def _catalog_root():
        from orchestrator import paths as opaths
        return opaths.CATALOG_DIR

    @staticmethod
    def _engine():
        """拿一个和 e2s 相同凭据的 engine。

        注意 e2s 没有 `_core()`；它是 `_paths.load_core()`。
        另外 SQLAlchemy 2.x 的 Engine 没有 exec_driver_sql，
        必须 connect() 出 Connection 才能执行 SQL。
        """
        from plugins.e2s import _paths
        return _paths.load_core().make_engine(None)

    @classmethod
    def _drop_db(cls, name):
        """DROP 掉测试库。只 drop 本用例生成的那个名字。"""
        eng = None
        try:
            eng = cls._engine()
            with eng.connect() as c:
                c.exec_driver_sql("DROP DATABASE IF EXISTS `%s`" % name)
                c.commit()
        except Exception as e:  # noqa: BLE001  清理失败不该让测试报错，但要说出来
            print("[warn] 清理测试库 %s 失败：%s" % (name, e))
        finally:
            if eng is not None:
                eng.dispose()

    def _login(self, uid):
        st, h, body = http("POST", self.base + "/api/login",
                           {"user_id": uid, "password": TEST_PWD})
        self.assertEqual(st, 200, body)
        return (h.get("Set-Cookie") or "").split(";")[0]

    def test_1_upload_rejects_non_table_file(self):
        ck = self._login("u_boss")
        st, body = _raw_post(self.base + "/api/import/upload?name=run.sh",
                             b"echo hi", {"Cookie": ck})
        self.assertEqual(st, 400, body)
        self.assertIn("只支持", body.get("error") or "")

    def test_2_cs_cannot_upload(self):
        ck = self._login("u_cs")
        st, body = _raw_post(
            self.base + "/api/import/upload?name=a.csv", b"a\n1\n", {"Cookie": ck})
        self.assertEqual(st, 403, body)

    def test_3_upload_preview_then_commit(self):
        ck = self._login("u_boss")
        csv = "城市,金额\n深圳,100\n广州,200\n".encode("utf-8")
        st, body = _raw_post(
            self.base + "/api/import/upload?name=%E6%B5%8B%E8%AF%95%E5%AF%BC%E5%85%A5.csv&db="
            + self.db, csv, {"Cookie": ck})
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("ok"), body)
        path = body.get("path")
        self.assertTrue(path.startswith("data/uploads/"), path)
        self._remember(path)
        tabs = body.get("tables") or []
        self.assertEqual(len(tabs), 1, body)
        cols = [c.get("name") for c in (tabs[0].get("columns") or [])]
        self.assertEqual(cols, ["城市", "金额"])

        # 预检阶段绝不能建表
        self.assertFalse(self._table_exists(self.db, tabs[0]["name"]),
                         "inspect 不应该写库")

        st, _, body = http("POST", self.base + "/api/import/commit",
                           {"path": path, "db": self.db, "table": "t_import_demo"},
                           headers={"Cookie": ck}, timeout=300)
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("ok"), body)
        commit = body
        d = body.get("data") or {}
        self.assertEqual(len(d.get("tables") or []), 1, d)
        self.assertEqual(int((d["tables"][0] or {}).get("rows") or 0), 2)
        self.assertTrue(self._table_exists(self.db, "t_import_demo"))

        # 导入后新库必须出现在库选择器里（即使查询账号还没被授权，
        # 列表用「实时库 ∪ catalog 目录」的并集，否则用户导完看不到）
        st, _, body = http("GET", self.base + "/api/dbs", headers={"Cookie": ck})
        self.assertEqual(st, 200, body)
        names = [x.get("name") for x in (body.get("items") or [])]
        self.assertIn(self.db, names, names)

        # queryable 必须如实反映"查询账号能不能看见"，不能谎报；
        # 导入接口的 query_ready 与列表口径要一致（否则用户被两头忽悠）
        from plugins.nl2s import db as nldb
        visible = self.db in set(nldb.list_databases())
        item = [x for x in body["items"] if x["name"] == self.db][0]
        self.assertEqual(item["queryable"], visible, item)
        self.assertEqual(commit.get("query_ready"), visible, commit.get("query_ready"))
        if not visible:
            self.assertIn(self.db, commit.get("grant_hint") or "",
                          "没授权时必须给出可照做的 GRANT 语句")

    def test_4_commit_rejects_path_outside_uploads(self):
        ck = self._login("u_boss")
        st, _, body = http("POST", self.base + "/api/import/commit",
                           {"path": "data/platform/platform.db", "db": self.db},
                           headers={"Cookie": ck})
        self.assertEqual(st, 400, body)
        self.assertIn("data/uploads", body.get("error") or "")

    def test_5_second_import_keeps_other_tables(self):
        """往同一个库再导一张表，不能把已有表的 catalog 索引冲掉。

        这是 e2s 的一个真实缺陷（已修）：generate() 只拿到本次建的表，
        直接覆盖 _index.json 会让这个库其它表从「权威表清单」里消失，
        nl2s 随后会把它们判成「不存在」。
        """
        ck = self._login("u_boss")
        for name, table in (("第一批.csv", "t_first"), ("第二批.csv", "t_second")):
            csv = ("地区,数量\n华南,1\n华北,2\n").encode("utf-8")
            st, body = _raw_post(
                self.base + "/api/import/upload?name=" + urllib.parse.quote(name)
                + "&db=" + self.db2, csv, {"Cookie": ck})
            self.assertEqual(st, 200, body)
            self._remember(body["path"])
            st, _, body = http("POST", self.base + "/api/import/commit",
                               {"path": body["path"], "db": self.db2, "table": table},
                               headers={"Cookie": ck}, timeout=300)
            self.assertEqual(st, 200, body)
            self.assertTrue(body.get("ok"), body)
            cat_path = (body.get("data") or {}).get("catalog_path")

        self.assertTrue(cat_path)
        idx = os.path.join(cat_path, "_index.json")
        with open(idx, encoding="utf-8") as f:
            names = [t["name"] for t in (json.load(f).get("tables") or [])]
        self.assertIn("t_first", names, "第二次导入把第一张表从索引里弄丢了：%s" % names)
        self.assertIn("t_second", names, names)

    def test_6_browser_origin_allowed_same_site_rejected(self):
        """浏览器一定会带 Origin：同源必须放行，跨源必须拒绝。

        这是最容易"测试全绿、页面上却 403"的一条：
        HTTP 测试默认不带 Origin，_cross_site 会直接放过；
        真实浏览器带 `Origin: http://127.0.0.1:8800`，必须与 Host 完全一致才算同源。
        """
        ck = self._login("u_boss")
        st, body = _raw_post(self.base + "/api/import/upload?name=ok.csv",
                             b"a\n1\n", {"Cookie": ck, "Origin": self.base})
        self.assertEqual(st, 200, body)
        self._remember(body.get("path"))

        st, body = _raw_post(self.base + "/api/import/upload?name=evil.csv",
                             b"a\n1\n",
                             {"Cookie": ck, "Origin": "http://evil.example"})
        self.assertEqual(st, 403, body)

    def _remember(self, rel_path):
        """记下上传目录，测试结束删掉，别把 data/uploads 越攒越多。"""
        if not rel_path:
            return
        real = os.path.join(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))), rel_path)
        self.__class__.uploads.append(os.path.dirname(real))

    # ---------- 工具 ----------
    @classmethod
    def _table_exists(cls, db, table):
        """表是否真的建出来了。查不到就抛，不要静默返回 False（会误判成没建成）。"""
        eng = cls._engine()
        try:
            with eng.connect() as c:
                row = c.exec_driver_sql(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema=%s AND table_name=%s",
                    (db, table)).scalar()
                return bool(row)
        finally:
            eng.dispose()


if __name__ == "__main__":
    unittest.main(verbosity=2)
