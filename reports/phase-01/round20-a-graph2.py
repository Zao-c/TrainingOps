
# -*- coding: utf-8 -*-
"""真实 graph invoke 复现多问句异常。"""
import os, sys, traceback, tempfile
sys.path.insert(0, os.getcwd())
os.environ["V2_LIBRARY_DB"] = os.path.abspath("assets/real/library.db")
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.agent.graph import build_graph
from src.agent.checkpointer import memory_checkpointer
from src.agent.runner import make_runtime

rag = RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
tmp=tempfile.mkdtemp()
rt=make_runtime(os.path.join(tmp,"biz.db"), fresh=True)
app=build_graph(rt, checkpointer=memory_checkpointer(), router=None,
                rag_service=rag, write_kind="difficulty", anomaly_service=None)
def st(msg):
    return {"intent":"UNKNOWN","training_run_id":None,"task_version_id":"TV-SYN-001",
            "evidence_refs":[],"pending_proposal":None,"error_code":None,
            "node_exec_info":{"user_message":msg}}
for tag,q in [("单问题","示教器是什么"),
              ("多问句","整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？")]:
    print("="*70); print(tag,q)
    try:
        out=app.invoke(st(q), {"configurable":{"thread_id":"T-"+tag}})
        info=out.get("node_exec_info") or {}
        print("  intent=",out.get("intent"),"refs=",out.get("evidence_refs"))
        print("  answer=",str(info.get("answer"))[:120].replace("\n"," / "))
        print("  sub_questions=",info.get("sub_questions"))
    except Exception:
        traceback.print_exc()
