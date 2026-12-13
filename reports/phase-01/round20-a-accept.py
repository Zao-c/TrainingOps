
# -*- coding: utf-8 -*-
"""Lead 验收项逐条验证。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.agent.multi_question import split_questions

def svc():
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode="multipath")

print("="*74); print("1) 连接词剥离一致性（必须与无前缀版结果一致）")
PAIRS=[("反重力推进器的功率是多少","还有反重力推进器的功率是多少"),
       ("超导磁悬浮车间的功率是多少","另外超导磁悬浮车间的功率是多少"),
       ("量子计算机的退相干时间是多少","还有就是量子计算机的退相干时间是多少"),
       ("反重力推进器的功率是多少","同时反重力推进器的功率是多少"),
       ("反重力推进器的功率是多少","此外反重力推进器的功率是多少"),
       ("反重力推进器的功率是多少","以及反重力推进器的功率是多少")]
allok=True
for base,pref in PAIRS:
    a=svc().search(base,"TV-SYN-001",3); b=svc().search(pref,"TV-SYN-001",3)
    ok = (len(a["citations"])==len(b["citations"]))
    if not ok: allok=False
    print("  %s base n=%d | pref n=%d | %s" % ("OK " if ok else "BAD",
          len(a["citations"]),len(b["citations"]),pref))
print("  一致性:", "全部通过" if allok else "有差异")

print("="*74); print("2) 拆分率（目标 >= 40/48）")
import json
rows=[json.loads(l) for l in open('evaluations/round20/round20_multi_question.jsonl',encoding='utf-8')]
n=sum(1 for r in rows if len(split_questions(r["query"]))>1)
print("  拆分率: %d / %d" % (n,len(rows)))

print("="*74); print("3) 子问题带连接词前缀的数量（目标 0）")
CONN=("还有","另外","还有就是","此外","同时","以及","然后","顺便","接着","其次")
cnt=0
for r in rows:
    for p in split_questions(r["query"]):
        if p.startswith(CONN): cnt+=1
print("  带连接词前缀的子问题: %d" % cnt)

print("="*74); print("4) 单问题零回归（10 条）")
SINGLE=["示教器是什么","二极管为啥只能一个方向通电","9V 电源点亮 LED 压降按多少算",
        "报警码 10036 是什么意思","机器人报警 10036 怎么处理","整流滤波稳压电路的作用",
        "工件坐标系如何标定","轨迹规划 碰撞检测","急停按钮的作用","PLC 与机器人的通讯方式"]
bad=[q for q in SINGLE if len(split_questions(q))!=1 or split_questions(q)[0]!=q]
print("  被拆/被改: %d / %d" % (len(bad),len(SINGLE)))

print("="*74); print("5) 混合问句：子问题1有证据、子问题2无证据（不得借用）")
q="示教器是什么，还有反重力推进器的功率是多少？"
parts=split_questions(q)
print("  拆分:", parts)
for p in parts:
    r=svc().search(p,"TV-SYN-001",3)
    print("    n=%d %-26s | %s" % (len(r["citations"]),r["reason"],p))
    for c in r["citations"]: print("        ",c["chunk_id"])
