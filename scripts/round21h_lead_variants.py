# -*- coding: utf-8 -*-
"""Round 21-H / Lead: 59 条独立表达变体的复测（意图路由 + 身份维度）。

为什么要重跑
------------
Round 21-G 用 59 条「与既有 149 条措辞不同」的表达做泛化检验，得到 33/59=55.93%，
并据此判定既有 81.21% 存在过拟合。本轮修复了身份与任务发布链路，
必须确认：变体准确率不是被身份问题污染出来的，并且 C1/C2 两个身份下路由表现一致
（路由不应依赖身份）。

与 21-G 的差异（必须写清，否则数字不可比）：
  21-G 走 DeterministicRouter.classify() 直连（router_only）；
  本轮额外走真实 HTTP（/api/agent/turn），取响应里的 intent 字段，
  并把身份作为独立维度记录。两者都报，口径分开。

用法：
  .venv/Scripts/python.exe scripts/round21h_lead_variants.py
输出：
  reports/phase-05/round21h-lead-variants.json
"""
from __future__ import annotations

import json
import os
import sys
import threading
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

VAR = os.path.join(ROOT, "evaluations", "phase-01", "round21g-intent-variants.jsonl")
OUT = os.path.join(ROOT, "reports", "phase-05", "round21h-lead-variants.json")

CATEGORY = {
    "ASK_STEP_KNOWLEDGE": "知识问答",
    "ASK_TODAY_TASK": "今日训练任务",
    "REQUEST_DIFFICULTY": "困难记录",
    "ASK_PROGRESS": "进度查询",
    "UNKNOWN": "普通闲聊/无关",
}

IDENTITIES = [("C1-SYN", "demo-student-a"), ("C2-SYN", "demo-student-b")]


def serve(app):
    from src.api.app import make_server
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])


def turn(url, msg, token, tid, timeout=120):
    d = json.dumps({"mode": "start", "thread_id": tid, "message": msg}).encode()
    req = urllib.request.Request(url + "/api/agent/turn", data=d,
                                 headers={"Content-Type": "application/json",
                                          "X-Session-Token": token}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    from src.api.app import V2Application
    import tempfile

    rows = []
    with open(VAR, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))

    # --- 轨道 A：router_only（与 21-G 完全同口径，可逐条对照）---
    from src.agent.nodes import DeterministicRouter
    from src.agent.input_guard import guard_input
    router = DeterministicRouter()
    track_a = []
    for rec in rows:
        g = guard_input(rec["text"])
        if g.get("blocked") or g.get("action") == "BLOCK":
            pred, path = "UNKNOWN", "guard"
        else:
            pred, path = router.classify(rec["text"]).value, "router"
        track_a.append(dict(rec, predicted=pred, path=path,
                            match=(pred == rec["expected_intent"])))

    # --- 轨道 B：真实 HTTP，按身份分别跑 ---
    tmp = tempfile.mkdtemp(prefix="r21h_var_")
    app = V2Application(os.path.join(tmp, "biz.db"),
                        os.path.join(tmp, "ckpt.db"),
                        os.path.join(tmp, "trace.jsonl"))
    srv, url = serve(app)
    track_b = []
    try:
        for ident, token in IDENTITIES:
            for i, rec in enumerate(rows):
                tid = "r21h-var-%s-%d" % (ident, i)
                err = None
                try:
                    b = turn(url, rec["text"], token, tid)
                    pred = str(b.get("intent") or "UNKNOWN")
                except Exception as exc:  # 记录而不是吞掉
                    pred, err = "ERROR", type(exc).__name__
                track_b.append(dict(rec, identity=ident, token=token,
                                    predicted=pred, error=err,
                                    match=(pred == rec["expected_intent"])))
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass

    def summarize(results, label):
        n = len(results)
        ok = sum(1 for r in results if r["match"])
        per_cat = {}
        for cat in sorted({r["category"] for r in results}):
            sub = [r for r in results if r["category"] == cat]
            hit = sum(1 for r in sub if r["match"])
            per_cat[cat] = dict(total=len(sub), hit=hit,
                                accuracy=round(hit / len(sub), 4) if sub else None)
        per_intent = {}
        for lab in sorted({r["expected_intent"] for r in results}):
            sub = [r for r in results if r["expected_intent"] == lab]
            hit = sum(1 for r in sub if r["match"])
            per_intent[lab] = dict(label=CATEGORY.get(lab, lab), total=len(sub),
                                   hit=hit,
                                   recall=round(hit / len(sub), 4) if sub else None)
        errs = [r for r in results if r.get("error")]
        return dict(label=label, n=n, hit=ok,
                    accuracy=round(ok / n, 4) if n else None,
                    by_category=per_cat, per_intent_recall=per_intent,
                    n_error=len(errs))

    out = dict(
        generated_for="Round 21-H / Lead 59-variant re-test",
        dataset=os.path.relpath(VAR, ROOT),
        n_variants=len(rows),
        track_a_router_only=summarize(track_a, "router_only (21-G 同口径)"),
        track_b_http={ident: summarize([r for r in track_b if r["identity"] == ident],
                                       "http/" + ident)
                      for ident, _ in IDENTITIES},
        track_a_rows=track_a, track_b_rows=track_b,
    )
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

    a = out["track_a_router_only"]
    print("=== 轨道 A：router_only（与 21-G 同口径）===")
    print("  %d/%d = %.2f%%" % (a["hit"], a["n"], a["accuracy"] * 100))
    print("=== 轨道 B：真实 HTTP，按身份 ===")
    for ident, s in out["track_b_http"].items():
        print("  %-8s %d/%d = %.2f%%  (errors=%d)" % (
            ident, s["hit"], s["n"], (s["accuracy"] or 0) * 100, s["n_error"]))
    print("\nsaved:", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
