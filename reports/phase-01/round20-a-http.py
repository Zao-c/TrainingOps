
# -*- coding: utf-8 -*-
"""Round 20 真实 HTTP 验证：sub_questions 结构化字段 + 引用隔离。"""
import json, os, sys, threading, time
sys.path.insert(0, os.getcwd())
EV = os.path.join(os.getcwd(), "reports", "phase-01", "test-evidence")
os.makedirs(EV, exist_ok=True)
os.environ["V2_LIBRARY_DB"] = os.path.abspath("assets/real/library.db")
os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "r20-exports")
import httpx
from src.api.app import V2Application, make_server

stamp="r20-a-%d" % int(time.time()*1000)
app=V2Application(os.path.join(EV,stamp+".db"), os.path.join(EV,stamp+"-ckpt.db"),
                  os.path.join(EV,stamp+"-trace.jsonl"))
srv=make_server(app,"127.0.0.1",0)
th=threading.Thread(target=srv.serve_forever,daemon=True); th.start()
base="http://127.0.0.1:%d" % srv.server_address[1]
H={"X-Session-Token":"demo-student-a"}

CASES=[
 ("部分有答案", "整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？"),
 ("任务书示例", "实验课分几组？每组负责什么？测电压和电流时万用表应该怎么接？"),
 ("单问题",   "示教器是什么"),
]
with httpx.Client(base_url=base,timeout=120.0) as c:
    for tag,q in CASES:
        r=c.post("/api/agent/turn",headers=H,
                 json={"mode":"start","thread_id":"t-%d"%int(time.time()*1e6),"message":q})
        j=r.json()
        print("="*76); print("%s | status=%d" % (tag,r.status_code))
        print("  n_rag_citations=%d" % len(j.get("rag_citations") or []))
        subs=j.get("sub_questions")
        print("  sub_questions=%s" % ("None" if subs is None else len(subs)))
        for s in (subs or []):
            print("    answerable=%-5s n_ids=%d reason=%-24s | %s" % (
                s.get("answerable"), len(s.get("chunk_ids") or []),
                s.get("reason"), s.get("sub_query")))
            for cid in (s.get("chunk_ids") or []): print("         ",cid)
        print("  answer:"); 
        for line in str(j.get("answer") or "").split("\n"): print("     ",line[:110])
srv.shutdown()
