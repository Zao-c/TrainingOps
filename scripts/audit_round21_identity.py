
# -*- coding: utf-8 -*-
"""验证：R20-D-046/S1 的差异是 identity(C1 vs C2) 导致，不是 top_k。"""
import json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope, resolve_material_scope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
import src.api.app as app_def
from src.api.app import DEMO_SESSIONS

R="reports/phase-01"
b=json.load(open(R+"/round21-b-evidence-raw.json",encoding="utf-8"))
from collections import Counter
print("=== B 数据的 identity 分布 ===")
print(Counter(tuple(r.get("identity") or []) for r in b["rows"]))
print()
q="KRL 语言里声明全局变量要用哪个关键字？"
for tok,label in (("demo-student-a","C1-SYN 一班"),("demo-student-b","C2-SYN 二班")):
    s=DEMO_SESSIONS[tok]
    ctx=TrustedContext.from_session(s["user_id"],s["role"],"TENANT-SYN",
                                    s["class_scope_ids"],"T","R")
    # 用真实 scope 解析
    import tempfile, time
    EV="reports/phase-01/test-evidence"
    stamp="audit-%d" % int(time.time()*1000)
    app=V2Application=None
    try:
        from src.api.app import V2Application
        app=V2Application(os.path.join(EV,stamp+".db"),os.path.join(EV,stamp+"-ckpt.db"),
                          os.path.join(EV,stamp+"-trace.jsonl"))
        with app.Session() as ss:
            scope=resolve_material_scope(ss,ctx)
    except Exception as e:
        scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL"))
        print("  (scope 解析失败，用全课程兜底:",e,")")
    svc=RealLibraryRAGService(ctx,db_path="assets/real/library.db",
                              material_scope=scope,query_mode="baseline")
    r=svc.search(q,"TV-SYN-001",top_k=5)
    ab=r.get("rag_multipath_abstain") or {}
    print("%s: n=%d resolved=%s reason=%s code=%s" % (
        label,len(r["citations"]),r["resolved"],r["reason"],ab.get("code")))
    print("   courses:", getattr(scope,"course_codes",None))
