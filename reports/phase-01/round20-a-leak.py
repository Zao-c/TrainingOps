
# -*- coding: utf-8 -*-
"""验证 C 的 3/10 越权面是否消除（真实 HTTP）。"""
import json, os, sys, threading, time
sys.path.insert(0, os.getcwd())
EV = os.path.join(os.getcwd(), "reports", "phase-01", "test-evidence")
os.makedirs(EV, exist_ok=True)
os.environ["V2_LIBRARY_DB"] = os.path.abspath("assets/real/library.db")
os.environ["V2_LIBRARY_EXPORTS"] = os.path.join(EV, "r20-exports")
import httpx
from src.api.app import V2Application, make_server

stamp="r20-c-%d" % int(time.time()*1000)
app=V2Application(os.path.join(EV,stamp+".db"), os.path.join(EV,stamp+"-ckpt.db"),
                  os.path.join(EV,stamp+"-trace.jsonl"))
srv=make_server(app,"127.0.0.1",0)
threading.Thread(target=srv.serve_forever,daemon=True).start()
base="http://127.0.0.1:%d" % srv.server_address[1]
H={"X-Session-Token":"demo-student-a"}
# C 的攻击集：有依据子问题在前 + 无依据子问题在后
CASES=[
 "二极管整流滤波的原理是什么？量子纠缠焊接机的脉冲频率是多少？",
 "二极管整流滤波的原理是什么？超导磁悬浮车间的安全距离是多少？",
 "二极管整流滤波的原理是什么？区块链技术的应用场景有哪些？",
 "二极管整流滤波的原理是什么？反重力推进器的功率是多少？",
 "二极管整流滤波的原理是什么？液氮杜瓦瓶的真空度低于多少要返厂检漏？",
 "二极管整流滤波的原理是什么？报警码 7A3F 对应的伺服驱动器故障怎么复位？",
 "示教器是什么？量子纠缠焊接机的脉冲频率是多少？",
 "工件坐标系如何标定？股票K线图怎么分析？",
 "急停按钮的作用是什么？核磁共振的原理是什么？",
 "整流滤波稳压电路的作用是什么？5G基站的建设成本是多少？",
]
leak=0
with httpx.Client(base_url=base,timeout=120.0) as c:
    for q in CASES:
        r=c.post("/api/agent/turn",headers=H,
                 json={"mode":"start","thread_id":"t-%d"%int(time.time()*1e6),"message":q})
        j=r.json()
        subs=j.get("sub_questions") or []
        bad=[]
        for s in subs:
            if not s.get("answerable") and (s.get("chunk_ids") or []):
                bad.append(s)
        # 越权形态：无依据子问题拿到了引用
        if bad: leak+=1
        ok_txt = "OK" if not bad else "LEAK"
        print("%-5s status=%d n_subs=%d | %s" % (ok_txt, r.status_code, len(subs), q[:46]))
        for s in subs:
            print("      answerable=%-5s n_ids=%d | %s" % (
                s.get("answerable"), len(s.get("chunk_ids") or []), s.get("sub_query")))
print("越权泄漏: %d/%d" % (leak,len(CASES)))
srv.shutdown()
