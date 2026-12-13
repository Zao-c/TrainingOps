"""集成验证：library_service 的 evidence_select hook 是否真的生效（真实库）。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from src.contracts import Role, TrustedContext
from src.rag import CourseRAGService, build_syn_index
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService

DB="assets/real/library.db"
g=runner.read_grants(DB)
ctx=TrustedContext.from_session("x",Role.STUDENT,"T-SYN",["C1-SYN"],"t","r")
tv=sorted(CourseRAGService(build_syn_index(),ctx).derive_allowed_task_versions())[0]
q="机器人描述一个目标位姿要给出几个数、分别是哪几个？"

def run(sel, ans_k=3):
    s=RealLibraryRAGService(ctx,db_path=DB,material_scope=runner.build_scope(g,["C1-SYN"]),
                            query_mode="baseline",candidate_k=10,answer_citation_k=ans_k,
                            evidence_select=sel)
    r=s.search(q,tv)
    ids=[c["chunk_id"] for c in r["citations"]]
    return s, r, ids

s_off, r_off, ids_off = run(False)
s_on,  r_on,  ids_on  = run(True)
print("关闭精选: n_cit=%d ids=%r" % (len(ids_off), ids_off))
print("开启精选: n_cit=%d ids=%r" % (len(ids_on), ids_on))
print("观测字段 evidence_select: off=%r on=%r" % (r_off.get("evidence_select"), r_on.get("evidence_select")))
print("last_select(applied=%r, gated_out=%r, fallback=%r)"
      % ((s_on.last_select or {}).get("applied"),
         (s_on.last_select or {}).get("gated_out"),
         (s_on.last_select or {}).get("fallback")))
print("关闭时 last_select =", s_off.last_select)
print("两者引用集合不同 =", set(ids_off) != set(ids_on))
print("精选后仍 <= answer_citation_k:", len(ids_on) <= 3)
print("所有 chunk_id 均为真实 REAL- 前缀:", all(i.startswith("REAL-") for i in ids_on))
