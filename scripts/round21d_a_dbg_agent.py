import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.contracts import Role, TrustedContext
from src.rag import CourseRAGService, build_syn_index
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService
from src.agent.nodes import make_ask_step_knowledge

DB="assets/real/library.db"
g=runner.read_grants(DB)
ctx=TrustedContext.from_session("x",Role.STUDENT,"T-SYN",["C1-SYN"],"t","r")
tv=sorted(CourseRAGService(build_syn_index(),ctx).derive_allowed_task_versions())[0]
svc=RealLibraryRAGService(ctx,db_path=DB,material_scope=runner.build_scope(g,["C1-SYN"]),query_mode="baseline",candidate_k=3,answer_citation_k=3)
node=make_ask_step_knowledge(None, svc)
q="时序电路分析时一般要先写出哪几种方程？"
patch=node({"user_message":q,"task_version_id":tv})
print("patch keys:", list(patch))
print("evidence_refs:", patch.get("evidence_refs"))
info=patch.get("node_exec_info") or {}
print("info keys:", list(info))
ro=info.get("rag_search_output")
print("rag_search_output:", json.dumps(ro, ensure_ascii=False)[:800] if ro else None)
print("answer:", str(info.get("answer"))[:200])
print("last_search n_candidates:", (svc.last_search or {}).get("n_candidates"))
