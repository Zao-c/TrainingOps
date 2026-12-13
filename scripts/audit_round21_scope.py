
# -*- coding: utf-8 -*-
"""精确定位：R20-D-046/S1 在二班真实 scope 下为何 0 条。"""
import os, sys, time
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope, resolve_material_scope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.api.app import DEMO_SESSIONS, V2Application

EV="reports/phase-01/test-evidence"
stamp="idv-%d" % int(time.time()*1000)
app=V2Application(os.path.join(EV,stamp+".db"),os.path.join(EV,stamp+"-ckpt.db"),
                  os.path.join(EV,stamp+"-trace.jsonl"))
q="KRL 语言里声明全局变量要用哪个关键字？"
for tok,tv in (("demo-student-a","TV-SYN-001"),("demo-student-b","TV-SYN-OTHER-CLASS")):
    s=DEMO_SESSIONS[tok]
    ctx=TrustedContext.from_session(s["user_id"],s["role"],"TENANT-SYN",
                                    s["class_scope_ids"],"T","R")
    with app.Session() as ss:
        scope=resolve_material_scope(ss,ctx)
    print("%-18s classes=%s" % (tok,s["class_scope_ids"]))
    print("   scope.course_codes =", getattr(scope,"course_codes",None))
    svc=RealLibraryRAGService(ctx,db_path="assets/real/library.db",
                              material_scope=scope,query_mode="baseline")
    try:
        r=svc.search(q,tv,top_k=5)
        ab=r.get("rag_multipath_abstain") or {}
        print("   n=%d resolved=%-5s reason=%-24s code=%s" % (
            len(r["citations"]),r["resolved"],r["reason"],ab.get("code")))
    except Exception as e:
        print("   EXCEPTION:",type(e).__name__,str(e)[:70])
