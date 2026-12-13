
# -*- coding: utf-8 -*-
"""决定性验证：C2 的 ROB-OP 样本在 C1 scope vs C2 scope 下的真实差异。"""
import os, sys, time
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope, resolve_material_scope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.api.app import DEMO_SESSIONS, V2Application

EV="reports/phase-01/test-evidence"
stamp="c2v-%d" % int(time.time()*1000)
app=V2Application(os.path.join(EV,stamp+".db"),os.path.join(EV,stamp+"-ckpt.db"),
                  os.path.join(EV,stamp+"-trace.jsonl"))

QS=[("R20-D-019/S1","RAPID 里 VAR、PERS、CONST 三种存储类型在初值和保持性上有什么区别？"),
    ("R20-D-020/S1","RAPID 程序架构由哪几部分组成，为什么只能有一个主程序？"),
    ("R20-D-046/S1","KRL 语言里声明全局变量要用哪个关键字？")]
print("%-16s %-10s %-8s %-8s %-26s" % ("sub","identity","n","abstain","code"))
print("-"*76)
for tok,tv,cls in (("demo-student-a","TV-SYN-001","C1-SYN"),
                   ("demo-student-b","TV-SYN-OTHER-CLASS","C2-SYN")):
    sd=DEMO_SESSIONS[tok]
    ctx=TrustedContext.from_session(sd["user_id"],sd["role"],"TENANT-SYN",
                                    sd["class_scope_ids"],"T","R")
    with app.Session() as ss:
        scope=resolve_material_scope(ss,ctx)
    print("# %s scope=%s" % (cls,getattr(scope,"course_codes",None)))
    for sid,q in QS:
        svc=RealLibraryRAGService(ctx,db_path="assets/real/library.db",
                                  material_scope=scope,query_mode="baseline")
        try:
            r=svc.search(q,tv,top_k=3)
            ab=r.get("rag_multipath_abstain") or {}
            print("%-16s %-10s %-8d %-8s %-26s" % (
                sid,cls,len(r["citations"]),ab.get("abstain"),ab.get("code")))
        except Exception as e:
            print("%-16s %-10s EXC %s" % (sid,cls,type(e).__name__))
    print()
