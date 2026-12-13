
# -*- coding: utf-8 -*-
"""复现 P0：连接词前缀导致库外实体被误判有依据。"""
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
QS=["反重力推进器的功率是多少",
    "还有反重力推进器的功率是多少",
    "另外超导磁悬浮车间的功率是多少",
    "还有就是量子计算机的退相干时间是多少",
    "同时反重力推进器的功率是多少"]
for q in QS:
    r=svc().search(q,"TV-SYN-001",3)
    ab=r.get("rag_multipath_abstain") or {}
    print("n=%d %-24s %-24s | %s" % (len(r["citations"]),r["reason"],ab.get("code"),q))
print()
print("=== 拆分输出 ===")
for q in ["示教器是什么，还有反重力推进器的功率是多少？",
          "示教器是什么，另外超导磁悬浮车间的功率是多少？"]:
    print(split_questions(q))
