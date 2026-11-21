# -*- coding: utf-8 -*-
"""Excel 导入的路径与文件名边界。

这两个函数是「上传」功能的安全边界，必须能挡住三类事：
  1. 借文件名穿越目录（`../../etc/passwd`）；
  2. 传可执行/脚本文件进来（.sh/.exe）；
  3. 确认导入时前端回传一个 data/uploads 之外的路径，
     让服务端去读本机任意文件并灌进数据库。

只测纯函数，不起 HTTP。
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from platform_app import server as S  # noqa: E402

CASES = []


def check(name, ok, detail=""):
    CASES.append((name, bool(ok), detail))


def raises(fn, *a):
    try:
        fn(*a)
        return False
    except ValueError:
        return True


def main():
    # ---- 文件名
    check("中文名保留", S.safe_upload_name("订单明细.xlsx") == "订单明细.xlsx")
    check("取 basename 防穿越",
          S.safe_upload_name("../../etc/passwd.csv") == "passwd.csv")
    check("反斜杠也当路径",
          S.safe_upload_name(r"C:\Users\x\报表.xlsx") == "报表.xlsx")
    check("拒绝脚本文件", raises(S.safe_upload_name, "run.sh"))
    check("拒绝无扩展名", raises(S.safe_upload_name, "passwd"))
    check("拒绝空名", raises(S.safe_upload_name, "   "))
    check("去掉危险符号",
          S.safe_upload_name('a<b>c:"d".csv') == "abcd.csv")
    long_name = "备" * 200 + ".xlsx"
    got = S.safe_upload_name(long_name)
    check("超长名被截断且保留扩展名",
          len(got) <= 120 and got.endswith(".xlsx"), len(got))

    # ---- 路径限制
    tmp = tempfile.mkdtemp(prefix="imp_paths_", dir=S.UPLOAD_ROOT)
    try:
        inside = os.path.join(tmp, "ok.csv")
        open(inside, "w", encoding="utf-8").write("a\n1\n")
        rel = S.rel_upload(inside)
        check("相对路径用正斜杠", "\\" not in rel, rel)
        check("uploads 内的文件可解析",
              os.path.samefile(S.resolve_upload_path(rel), inside))
        check("绝对路径（uploads 内）也可解析",
              os.path.samefile(S.resolve_upload_path(inside), inside))

        outside = os.path.join(tempfile.gettempdir(), "evil.csv")
        open(outside, "w", encoding="utf-8").write("a\n1\n")
        try:
            check("uploads 外的绝对路径被拒",
                  raises(S.resolve_upload_path, outside))
        finally:
            os.remove(outside)

        check("相对穿越被拒",
              raises(S.resolve_upload_path, "data/platform/platform.db"))
        check("空路径被拒", raises(S.resolve_upload_path, ""))
        check("不存在的文件被拒",
              raises(S.resolve_upload_path, rel.replace("ok.csv", "nope.csv")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    bad = [c for c in CASES if not c[1]]
    for name, ok, detail in CASES:
        print("%-4s %-34s %s" % ("OK" if ok else "FAIL", name, detail))
    print("\n用例 %d 条，失败 %d 条" % (len(CASES), len(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
