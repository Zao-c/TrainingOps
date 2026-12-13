
# -*- coding: utf-8 -*-
"""直接调用节点，抓多问句路径的真实异常。"""
import os, sys, traceback
sys.path.insert(0, os.getcwd())
os.environ["V2_LIBRARY_DB"] = os.path.abspath("assets/real/library.db")
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.agent import nodes as N

rag = RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
q="整流滤波稳压电路的作用是什么？反重力推进器的功率是多少？"
st={"intent":"ASK_STEP_KNOWLEDGE","task_version_id":"TV-SYN-001",
    "evidence_refs":[],"node_exec_info":{"user_message":q}}
ask=N.make_ask_step_knowledge(runtime=None, rag_service=rag)
try:
    p=ask(st)
    print("OK, keys:", list((p.get("node_exec_info") or {}).keys()))
    print("subs:", p["node_exec_info"].get("sub_questions"))
except Exception:
    traceback.print_exc()
