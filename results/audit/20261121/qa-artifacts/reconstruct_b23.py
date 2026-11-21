# -*- coding: utf-8 -*-
"""QA 辅助：把首轮实测响应（responses/B2.json、B3.json）回填为用例记录。

背景：首轮 phase_b 在 B4 处因脚本缺陷中断，B2/B3 的响应证据已落盘但用例记录未写。
本脚本只读取已有证据文件、不发起任何新请求，把两条用例补进 results_B.json。
"""
import json
import os
import sys

ROOT = os.getcwd()
OUT = os.path.join(ROOT, "results", "audit", "20261121", "qa-artifacts")


def trunc(v, n=700):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    s = s.replace("\n", "\\n")
    return s if len(s) <= n else s[:n] + "...(截断)"


def load_resp(cid):
    with open(os.path.join(OUT, "responses", cid + ".json"), encoding="utf-8") as f:
        return json.load(f)


def build_b2():
    d = load_resp("B2")
    b = d["body"]
    ans = b.get("answer") or ""
    golden = ["6299", "5699", "5399", "3999", "3398"]
    hit = [g for g in golden if g in ans]
    ok = d["status"] == 200 and b.get("ok") is True and len(hit) >= 3
    return {
        "id": "B2", "type": "E2E",
        "cmd": 'POST /api/chat {"text":"销售额最高的前5个商品"}',
        "expect": "200；ok=true；答案含黄金值（6299/5699/5399/3999/3398 至少 3 个）",
        "ok": ok, "ms": d.get("ms"),
        "actual": trunc("status=%s ok=%s plugin=%s hops=%s 命中=%s answer=%s"
                        % (d["status"], b.get("ok"), b.get("plugin"),
                           b.get("llm_hops"), hit, trunc(ans, 320))),
        "note": "首轮实测响应证据回填（原始响应见 responses/B2.json，未重新请求）",
    }


def build_b3():
    d = load_resp("B3")
    b = d["body"]
    ans = b.get("answer") or ""
    ok = d["status"] == 200 and b.get("ok") is True and \
        ("completed" in ans.lower() or "已完成" in ans)
    return {
        "id": "B3", "type": "E2E",
        "cmd": 'POST /api/chat {"text":"订单 SO202601050001 什么状态"}',
        "expect": "200；ok=true；答出 completed / 已完成",
        "ok": ok, "ms": d.get("ms"),
        "actual": trunc("status=%s ok=%s plugin=%s hops=%s answer=%s"
                        % (d["status"], b.get("ok"), b.get("plugin"),
                           b.get("llm_hops"), trunc(ans, 320))),
        "note": "首轮实测响应证据回填（原始响应见 responses/B3.json，未重新请求）",
    }


def main():
    path = os.path.join(OUT, "results_B.json")
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    cases = payload.get("cases") or []
    exist = {c.get("id") for c in cases}
    for fn in (build_b2, build_b3):
        c = fn()
        if c["id"] not in exist:
            cases.append(c)
            exist.add(c["id"])
    cases.sort(key=lambda c: c.get("id") or "")
    payload["cases"] = cases
    payload["total"] = len(cases)
    payload["passed"] = sum(1 for c in cases if c["ok"])
    payload["failed"] = payload["total"] - payload["passed"]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
    print("results_B.json: total=%d passed=%d failed=%d"
          % (payload["total"], payload["passed"], payload["failed"]))
    for c in cases:
        print(("PASS " if c["ok"] else "FAIL ") + c["id"])


if __name__ == "__main__":
    sys.exit(main())
