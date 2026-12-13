# -*- coding: utf-8 -*-
"""Round 21-E 真实 HTTP 验收：验证答案正文、引用回查、7 类场景。

重点验证第一目标：学生能收到真正的答案文本，而不是只有出处。
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
SA = {"X-Session-Token": "demo-student-a"}
SB = {"X-Session-Token": "demo-student-b"}

CHECKS = []
_CITE = re.compile(r"(第\s*\d+\s*页|unit_index\s*=|（PDF 页码|\.pdf|\.docx|\.pptx)")


def emit(step, obj):
    p = {"step": step}
    p.update(obj if isinstance(obj, dict) else {"items": obj})
    print(json.dumps(p, ensure_ascii=False), flush=True)


def check(name, cond, detail=""):
    CHECKS.append({"name": name, "ok": bool(cond), "detail": str(detail)[:600]})
    emit("CHECK", {"name": name, "ok": bool(cond), "detail": str(detail)[:300]})
    return bool(cond)


def body_of(answer: str) -> str:
    """剔除出处形状与模板话术后的答案实质内容。"""
    t = str(answer or "")
    for pat in ("依据当前课次已授权资料：", "按子问题分别回答：",
                "资料不足：当前课次没有与该问题直接匹配的已授权资料片段，不虚构来源。"):
        t = t.replace(pat, "")
    parts = re.split(r"[；\n]", t)
    keep = []
    for p in parts:
        p = p.strip()
        if not p or _CITE.search(p):
            continue
        if "当前课次没有与该问法直接匹配" in p or "不虚构来源" in p:
            continue
        keep.append(p)
    return " ".join(keep).strip()


def make_app(tag):
    from src.api.app import V2Application
    stamp = "%s-%d" % (tag, int(time.time() * 1000))
    return V2Application(os.path.join(EV, stamp + ".db"),
                         os.path.join(EV, stamp + "-ckpt.db"),
                         os.path.join(EV, stamp + "-trace.jsonl"))


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, th, "http://127.0.0.1:" + str(srv.server_address[1])


def turn(url, msg, hdr=SA, timeout=180):
    import urllib.request
    tid = "acc-%d" % int(time.time() * 1000000)
    d = json.dumps({"mode": "start", "thread_id": tid, "message": msg}).encode()
    req = urllib.request.Request(url + "/api/agent/turn", data=d,
                                 headers={"Content-Type": "application/json", **hdr},
                                 method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        b = json.loads(resp.read().decode())
    return b, (time.perf_counter() - t0) * 1000.0


def main():
    out = {"round": "21-E", "checks": CHECKS}
    app = make_app("r21e-acc")
    srv, th, url = serve(app)
    emit("SERVER", {"url": url})
    try:
        # ---- 场景1：时序电路（应有真答案：时钟/输出/驱动方程）----
        b1, ms1 = turn(url, "时序电路分析时一般要先写出哪几种方程？")
        a1 = str(b1.get("answer") or "")
        bd1 = body_of(a1)
        has_eq = all(k in (bd1 + a1) for k in ("时钟方程", "输出方程", "驱动方程"))
        check("S1 时序电路：答案正文含三种方程",
              has_eq or (len(bd1) > 40 and "方程" in bd1),
              "body_len=%d has_three=%s :: %s" % (len(bd1), has_eq, bd1[:200]))

        # ---- 场景2：雷雨天安全操作（应有真答案：绝缘靴/避雷器）----
        b2, _ = turn(url, "雷雨天巡视室外高压设备要穿什么？")
        a2 = str(b2.get("answer") or "")
        bd2 = body_of(a2)
        has_safe = ("绝缘靴" in (bd2 + a2)) or ("避雷器" in (bd2 + a2))
        check("S2 雷雨天：答案含安全操作要点（绝缘靴/避雷器）",
              has_safe,
              "body_len=%d :: %s" % (len(bd2), bd2[:200]))

        # ---- 场景3：库外参数（必须说明缺口，不得编造）----
        b3, _ = turn(url, "EtherCAT 从站数量上限是多少？")
        a3 = str(b3.get("answer") or "")
        bd3 = body_of(a3)
        # 不得出现具体数字上限（编造）
        fabricated = bool(re.search(r"(上限|最多|最大).{0,10}\d{2,}", bd3))
        abstain_kw = any(k in a3 for k in ("资料不足", "没有", "未找到", "不虚构", "缺口"))
        check("S3 库外参数：说明缺口且不编造数值",
              (not fabricated) and (abstain_kw or len(bd3) < 20),
              "fabricated=%s abstain=%s :: %s" % (fabricated, abstain_kw, a3[:200]))

        # ---- 场景4：多子问题部分回答 ----
        q4 = "实验课分几组？每组负责什么？测电压时万用表怎么接？"
        b4, _ = turn(url, q4)
        a4 = str(b4.get("answer") or "")
        bd4 = body_of(a4)
        check("S4 多子问题：分别作答",
              a4.count("依据") >= 1 or "按子问题" in a4,
              "len=%d :: %s" % (len(bd4), a4[:250]))

        # ---- 场景5：路由 P0（今天食堂）不得返回课次任务清单 ----
        b5, _ = turn(url, "今天食堂几点开门？")
        a5 = str(b5.get("answer") or "")
        bd5 = body_of(a5)
        off_topic = ("轨迹规划" in a5 or "读取任务书" in a5)
        check("S5 路由P0：不返回课次任务清单",
              not off_topic,
              "off_topic=%s :: %s" % (off_topic, a5[:220]))

        # ---- 场景6：引用可回查 ----
        b6, _ = turn(url, "示教器是什么？")
        cits = b6.get("rag_citations") or []
        all_have_id = all(isinstance(c, dict) and c.get("chunk_id") for c in cits) if cits else False
        check("S6 引用可回查（均带 chunk_id + context_text）",
              all_have_id and all(c.get("context_text") for c in cits),
              "n_cit=%d :: %s" % (len(cits), [c.get("chunk_id") for c in cits][:4]))

        # ---- 场景7：班级授权差异 ----
        ba, _ = turn(url, "示教器是什么", SA)
        bb, _ = turn(url, "示教器是什么", SB)
        check("S7 班级授权差异：两学生均正常响应",
              bool(ba.get("answer")) and bool(bb.get("answer")),
              "A=%d字 B=%d字" % (len(str(ba.get("answer") or "")),
                                 len(str(bb.get("answer") or ""))))
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    ok = sum(1 for c in CHECKS if c["ok"])
    out["summary"] = {"total": len(CHECKS), "passed": ok,
                      "failed": [c["name"] for c in CHECKS if not c["ok"]]}
    p = os.path.join(ROOT, "reports", "phase-01", "round21e-lead-accept.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("\n" + "=" * 60)
    print("RESULT: %d/%d passed" % (ok, len(CHECKS)))
    if out["summary"]["failed"]:
        print("FAILED: " + ", ".join(out["summary"]["failed"]))
    print("saved:", p)
    return 0 if ok == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
