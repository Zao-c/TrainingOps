
# -*- coding: utf-8 -*-
"""验证 candidate_ids 观测字段。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
def ctx():
    return TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R")
def sc():
    return MaterialScope(course_codes=("ELEC","ROB-OFL","RAG-V1","PLAN-918"))
print("%-6s %-6s %-8s %-8s %-10s %-10s" % ("cand","ans","n_cand","n_cit","len(cand_ids)","一致?"))
for ck,ak in ((3,3),(10,3),(10,10)):
    s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc(),
                            candidate_k=ck,answer_citation_k=ak)
    r=s.search("示教器是什么","TV-SYN-001")
    cids=r.get("candidate_ids") or []
    print("%-6d %-6d %-8d %-8d %-10d %-10s" % (
        ck,ak,r["n_candidates"],r["n_citations"],len(cids),
        "OK" if len(cids)==r["n_candidates"] else "MISMATCH"))
    if ck==10 and ak==10:
        print("   candidate_ids:",cids[:3],"...")
        print("   citations    :",[c["chunk_id"] for c in r["citations"]][:3],"...")
print()
print("=== multipath 分支 ===")
s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc(),
                        candidate_k=10,answer_citation_k=10,query_mode="multipath")
r=s.search("示教器是什么","TV-SYN-001",multipath=True)
print("  n_candidates=%s len(candidate_ids)=%s n_citations=%s" % (
    r["n_candidates"],len(r.get("candidate_ids") or []),r["n_citations"]))
print()
print("=== 拒答时 candidate_ids 仍有值（证明是候选不是引用）===")
s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc(),
                        candidate_k=10,answer_citation_k=10)
r=s.search("反重力推进器的功率是多少","TV-SYN-001")
print("  n_candidates=%s len(candidate_ids)=%s n_citations=%s resolved=%s" % (
    r["n_candidates"],len(r.get("candidate_ids") or []),r["n_citations"],r["resolved"]))
