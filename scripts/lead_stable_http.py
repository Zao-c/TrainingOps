# -*- coding: utf-8 -*-
"""Lead 稳定状态 HTTP 验收：6 个重点问题 + 5 路由，grounded 模式。"""
import json, os, sys, threading, time, urllib.request
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EV = os.path.join(ROOT, "reports", "phase-01", "test-evidence")
os.environ["V2_RAG_ANSWER_MODE"] = "grounded"
SA = {"X-Session-Token": "demo-student-a"}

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
    return srv, "http://127.0.0.1:" + str(srv.server_address[1])

def turn(url, msg):
    tid = "e-%d" % int(time.time() * 1000000)
    d = json.dumps({"mode": "start", "thread_id": tid, "message": msg}).encode()
    req = urllib.request.Request(url + "/api/agent/turn", data=d,
        headers={"Content-Type": "application/json", **SA}, method="POST")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=180) as resp:
        b = json.loads(resp.read().decode())
    return b, round((time.perf_counter() - t0) * 1000.0, 1)

QUESTIONS = [
 ("Q1", "时序电路分析要写出哪几种方程"),
 ("Q2", "雷雨天巡视室外高压设备要穿什么"),
 ("Q3", "EtherCAT 从站数量上限是多少"),
 ("Q4", "LM317 最大输出电流是多少"),
 ("Q5", "工业机器人坐标系设置操作步骤"),
 ("Q6", "实验课分几组？另外时序电路分析要写哪几种方程？"),
 ("R1", "今天的课讲什么内容"),
 ("R2", "今天要完成什么训练任务"),
 ("R3", "今天训练遇到困难，帮我记录"),
 ("R4", "今天食堂几点开门"),
 ("R5", "刷卡记录在哪里"),
]
app = make_app("r21e-lead-stable")
srv, url = serve(app)
out = {"mode": "grounded", "questions": []}
try:
    for cid, q in QUESTIONS:
        try:
            b, ms = turn(url, q)
            cits = b.get("rag_citations") or []
            out["questions"].append(dict(
                id=cid, query=q, answer=str(b.get("answer") or ""),
                n_citations=len(cits),
                citation_ids=[c.get("chunk_id") for c in cits if isinstance(c, dict)][:6],
                retrieval_status=b.get("retrieval_status"),
                intent=b.get("intent"), latency_ms=ms,
            ))
        except Exception as exc:
            out["questions"].append(dict(id=cid, query=q, error=type(exc).__name__))
finally:
    srv.shutdown()
path = os.path.join(ROOT, "reports", "phase-01", "round21e-lead-stable-http.json")
json.dump(out, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("saved", path)
for r in out["questions"]:
    a = r.get("answer", "")
    flat = a[:90].replace(chr(10), " ").replace(chr(13), " ")
    print("%-4s %-32s len=%-5d ncit=%-3s %s" % (
        r["id"], r["query"][:30], len(a), r.get("n_citations"), flat))
