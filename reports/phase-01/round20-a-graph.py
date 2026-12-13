
# -*- coding: utf-8 -*-
"""直接 invoke graph，抓多问句真实异常。"""
import os, sys, traceback, tempfile
sys.path.insert(0, os.getcwd())
os.environ["V2_LIBRARY_DB"] = os.path.abspath("assets/real/library.db")
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.agent.graph import build_graph
from src.agent.checkpointer import memory_checkpointer

rag = RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
tmp=tempfile.mkdtemp()
from src.tools.runtime import make_runtime
rt=make_runtime(os.path.join(tmp,"biz.db"), fresh=True)
app=build_graph(rt, checkpointer=memory_checkpointer(), router=None, rag_service=rag)
q="整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？"
st={"intent":"UNKNOWN","training_run_id":rt.repo.__class__.__name__,
    "task_version_id":"TV-SYN-001","evidence_refs":[],"pending_proposal":None,
    "error_code":None,"node_exec_info":{"user_message":q}}
try:
    out=app.invoke(st, {"configurable":{"thread_id":"T-1"}})
    info=out.get("node_exec_info") or {}
    print("OK intent=",out.get("intent"),"answer=",str(info.get("answer"))[:80])
except Exception:
    traceback.print_exc()
