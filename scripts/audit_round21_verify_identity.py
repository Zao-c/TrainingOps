
# -*- coding: utf-8 -*-
"""核实 Lead 的两种身份实测 + 定位 23/35 的具体成因。"""
import json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService

R="reports/phase-01"
# 1) 核实两种身份
q="KRL 语言里声明全局变量要用哪个关键字？"
CASES=[("C1-SYN","TV-SYN-001","demo-student-a"),
       ("C2-SYN","TV-SYN-OTHER-CLASS","demo-student-b")]
for cls,tv,tok in CASES:
    from src.api.app import DEMO_SESSIONS
    s=DEMO_SESSIONS[tok]
    ctx=TrustedContext.from_session(s["user_id"],s["role"],"TENANT-SYN",
                                    s["class_scope_ids"],"T","R")
    sc=MaterialScope(course_codes=("ELEC","ROB-OFL","RAG-V1","PLAN-918"))
    svc=RealLibraryRAGService(ctx,db_path="assets/real/library.db",
                              material_scope=sc,query_mode="baseline")
    try:
        r=svc.search(q,tv,top_k=5)
        ab=r.get("rag_multipath_abstain") or {}
        print("%-8s %-22s n=%d resolved=%-5s reason=%-24s code=%s" % (
            cls,tv,len(r["citations"]),r["resolved"],r["reason"],ab.get("code")))
    except Exception as e:
        print("%-8s %-22s EXCEPTION %s" % (cls,tv,type(e).__name__))

print()
# 2) A 的 recall JSON 里这条的记录
a=json.load(open(R+"/round21-a-recall.json",encoding="utf-8"))
for r in a["results"]:
    if r["parent_id"]=="R20-D-046":
        print("A-recall %s/%s answerable=%-5s n_returned=%s resolved=%s abstain=%s" % (
            r["parent_id"],r["sub_id"],r["answerable"],r.get("n_returned"),
            r.get("retrieval_resolved"),r.get("abstain")))
        print("   query:",r["query"])
print()
# 3) A 的 layers JSON 里这条
al=json.load(open(R+"/round21-a-layers.json",encoding="utf-8"))
for r in al["all"]:
    if r["parent_id"]=="R20-D-046":
        print("A-layers %s/%s answerable=%-5s service_n=%s abstain=%s" % (
            r["parent_id"],r["sub_id"],r["answerable"],r.get("service_n"),r.get("abstain")))
