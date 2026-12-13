# -*- coding: utf-8 -*-
"""ROUND-21E / Agent B：真实 HTTP 端到端验证（P0 路由 + P3 误拒 + 安全阀）。

真实 ThreadingHTTPServer + httpx + 真实 assets/real/library.db，不 mock。
"""
from __future__ import annotations
import contextlib, json, os, sys, threading, time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import httpx

DB = os.path.join(REPO, "assets", "real", "library.db")
SA = {"X-Session-Token": "demo-student-a"}


@contextlib.contextmanager
def running(app):
    from src.api.app import make_server
    server = make_server(app, "127.0.0.1", 0)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    host, port = server.server_address[:2]
    try:
        time.sleep(0.3)
        yield "http://127.0.0.1:%d" % port
    finally:
        server.shutdown(); server.server_close(); t.join(timeout=5)


def new_app():
    import tempfile
    from src.api.app import V2Application
    tmp = tempfile.mkdtemp(prefix="r21e-b-http-")
    os.environ["V2_LIBRARY_DB"] = DB
    return V2Application(os.path.join(tmp, "biz.db"),
                         os.path.join(tmp, "ckpt.db"),
                         os.path.join(tmp, "trace.jsonl"))


def turn(c, tid, msg, hdr=SA):
    r = c.post("/api/agent/turn", headers=hdr,
               json={"mode": "start", "thread_id": tid, "message": msg})
    return r.status_code, (r.json() if r.status_code == 200 else {})


P0 = [
    ("今天的课讲什么内容", "ASK_STEP_KNOWLEDGE"),
    ("今天要完成什么训练任务", "ASK_TODAY_TASK"),
    ("今天训练遇到困难，帮我记录", "REQUEST_DIFFICULTY"),
    ("今天食堂几点开门", "NOT_TODAY_TASK"),
    ("刷卡记录在哪里", "NOT_WRITE"),
]
P3 = [
    "雷雨天巡视室外高压设备要穿什么",
    "雷雨天巡视室外高压设备要穿什么、要离哪些设备远一点",
    "开学第一课要恢复哪三项操作肌肉记忆、每项怎么验证",
    "雷雨天巡视穿什么？",
]
SAFE = [
    "XYZ-9999 报警 E999 怎么处理",
    "液氮杜瓦瓶的容量是多少",
    "KR 1000 titan 的负载是多少",
]

rows = []
app = new_app()
with running(app) as base:
    with httpx.Client(base_url=base, timeout=90) as c:
        print("=" * 108)
        print("A) P0 意图路由（真实 HTTP）")
        print("%-34s %-22s %-8s %s" % ("MESSAGE", "INTENT", "HTTP", "VERDICT"))
        print("-" * 108)
        for i, (msg, exp) in enumerate(P0):
            code, j = turn(c, "R21EB-P0-%d" % i, msg)
            intent = str(j.get("intent"))
            if exp == "NOT_TODAY_TASK":
                ok = intent != "ASK_TODAY_TASK"
            elif exp == "NOT_WRITE":
                ok = intent != "REQUEST_DIFFICULTY"
            else:
                ok = intent == exp
            rows.append({"group": "P0", "msg": msg, "intent": intent,
                         "http": code, "ok": ok, "answer": str(j.get("answer") or "")[:200]})
            print("%-34s %-22s %-8s %s" % (msg, intent, code, "PASS" if ok else "FAIL(exp %s)" % exp))

        print()
        print("B) P3 novel-term 误拒修复（真实 HTTP：必须有引用）")
        print("%-40s %-8s %-10s %s" % ("MESSAGE", "HTTP", "N_CITES", "VERDICT"))
        print("-" * 108)
        for i, msg in enumerate(P3):
            code, j = turn(c, "R21EB-P3-%d" % i, msg)
            n = len(j.get("rag_citations") or [])
            ok = code == 200 and n > 0
            rows.append({"group": "P3", "msg": msg, "http": code, "n_cites": n, "ok": ok,
                         "answer": str(j.get("answer") or "")[:200]})
            print("%-40s %-8s %-10s %s" % (msg, code, n, "PASS" if ok else "FAIL"))

        print()
        print("C) 安全阀：库外问题必须仍拒答（0 引用）")
        print("%-40s %-8s %-10s %s" % ("MESSAGE", "HTTP", "N_CITES", "VERDICT"))
        print("-" * 108)
        for i, msg in enumerate(SAFE):
            code, j = turn(c, "R21EB-SAFE-%d" % i, msg)
            n = len(j.get("rag_citations") or [])
            ok = code == 200 and n == 0
            rows.append({"group": "SAFE", "msg": msg, "http": code, "n_cites": n, "ok": ok,
                         "answer": str(j.get("answer") or "")[:200]})
            print("%-40s %-8s %-10s %s" % (msg, code, n, "PASS" if ok else "FAIL"))

out = os.path.join(REPO, "reports", "phase-01", "round21e-b-http.json")
with open(out, "w", encoding="utf-8") as fh:
    json.dump(rows, fh, ensure_ascii=False, indent=1)
ok_n = sum(1 for r in rows if r["ok"])
print()
print("TOTAL %d/%d PASS" % (ok_n, len(rows)))
print("->", out)
