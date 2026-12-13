
import os, sys, json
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
st={"intent":"ASK_STEP_KNOWLEDGE","task_version_id":"TV-SYN-001","evidence_refs":[],
    "node_exec_info":{"user_message":q}}
p=N.make_ask_step_knowledge(runtime=None, rag_service=rag)(st)
ro=p["node_exec_info"]["rag_search_output"]
print("sub_questions keys:", [list(s.keys()) for s in ro["sub_questions"]])
print("verify input chunk_ids:", [s.get("chunk_ids") for s in ro["sub_questions"]])
st2={**st,**p}; st2["node_exec_info"]={**(st.get("node_exec_info") or {}),**(p.get("node_exec_info") or {})}
v=N.make_verify_citations(runtime=None, rag_service=rag)(st2)
print("verify answer:", str(v["node_exec_info"]["answer"])[:100].replace("\n"," / "))
print("per_sub:", v["node_exec_info"]["rag_verification"]["sub_questions"])
