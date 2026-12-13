# -*- coding: utf-8 -*-
"""提交后最终冒烟：真实 HTTP 走一遍教师工作台核心路径。"""
import json, os, sys, tempfile, threading, urllib.request, urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.api.app import V2Application, make_server

tmp = tempfile.mkdtemp(prefix="d03_final_")
app = V2Application(os.path.join(tmp,"b.db"), os.path.join(tmp,"c.db"), os.path.join(tmp,"t.jsonl"))
srv = make_server(app, "127.0.0.1", 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = "http://127.0.0.1:%d" % srv.server_address[1]

def call(p, tok="", m="GET", b=None):
    h = {"Content-Type":"application/json"}
    if tok: h["X-Session-Token"]=tok
    d = json.dumps(b).encode() if b is not None else None
    req = urllib.request.Request(base+p, data=d, headers=h, method=m)
    try:
        with urllib.request.urlopen(req, timeout=30) as r: return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode())
        except Exception: return e.code, {}

T="demo-teacher-1"; S="demo-student-a"; R=[]
def ck(n,c,x=""): R.append((n,bool(c),x)); print(("[PASS] " if c else "[FAIL] ")+n)

# 学生走完整流程
ck("领取", call("/api/student/tasks/TV-SYN-001/claim", S, "POST", {})[0]==201)
ck("进度", call("/api/student/tasks/TV-SYN-001/progress", S, "POST", {"step_no":1})[0]==201)
ck("提交", call("/api/student/tasks/TV-SYN-001/submit", S, "POST", {})[0]==201)
# 教师看板
st,j = call("/api/teacher/dashboard/tasks", T)
ck("看板 200", st==200, st)
t=(j.get("tasks") or [{}])[0]
ck("应参与=1", t.get("total_students")==1, t.get("total_students"))
ck("已提交=1", t.get("submitted_count")==1)
ck("完成率=100", t.get("completion_rate")==100, t.get("completion_rate"))
ck("metrics 六项声明齐", all(k in (t.get("metrics") or [{}])[0] for k in ("name","numerator","denominator","status_definition","rule","source_table","scope")))
# 待核验 -> 批量核验
st,j = call("/api/teacher/dashboard/pending", T)
pend = j.get("records") or []
ck("待核验=1", len(pend)==1, len(pend))
cid = pend[0]["claim_id"] if pend else ""
st,j = call("/api/teacher/reviews/batch", T, "POST", {"operation_id":"OP-FINAL-1","items":[{"claim_id":cid,"verdict":"verified","comment":"最终冒烟"}]})
ck("批量核验 success", j.get("success")==1, j.get("success"))
# 重复 -> already_processed
st,j = call("/api/teacher/reviews/batch", T, "POST", {"operation_id":"OP-FINAL-2","items":[{"claim_id":cid,"verdict":"rejected"}]})
ck("重复 -> already_processed", (j.get("items") or [{}])[0].get("result")=="already_processed")
# 看板已核验
st,j = call("/api/teacher/dashboard/tasks", T)
t=(j.get("tasks") or [{}])[0]
ck("已核验=1", t.get("verified_count")==1, t.get("verified_count"))
ck("核验率=100", t.get("verify_rate")==100, t.get("verify_rate"))
ck("待核验清零", len((call("/api/teacher/dashboard/pending", T)[1].get("records") or []))==0)
# 越权
ck("学生看板 403", call("/api/teacher/dashboard/classes", S)[0]==403)
ck("跨班 403", call("/api/teacher/dashboard/tasks?class_id=C2-SYN", T)[0]==403)
ck("身份字段 400", call("/api/teacher/reviews/batch", T, "POST", {"user_id":"x","items":[]})[0]==400)
bad=[x for x in R if not x[1]]
print()
print("RESULT: %d/%d PASS" % (len(R)-len(bad), len(R)))
