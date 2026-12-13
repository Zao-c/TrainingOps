
# -*- coding: utf-8 -*-
"""task-18 自测：默认一致性 + candidate_k=10 生效 + 三数区分。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.contracts.errors import ContractError
from src.rag.library_service import (RealLibraryRAGService, resolve_candidate_k,
                                     DEFAULT_CANDIDATE_K, VALID_CANDIDATE_KS)

def ctx():
    return TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R")
def sc():
    return MaterialScope(course_codes=("ELEC","ROB-OFL","RAG-V1","PLAN-918"))

print("="*72); print("1) resolve_candidate_k 解析规则")
print("  默认:", resolve_candidate_k(None, env={}))
print("  env=10:", resolve_candidate_k(None, env={"V2_RAG_CANDIDATE_K":"10"}))
print("  构造参数=5:", resolve_candidate_k(5, env={"V2_RAG_CANDIDATE_K":"10"}))
for bad in ("", "abc", "7", "10 ", "0", "-1"):
    try:
        v=resolve_candidate_k(None, env={"V2_RAG_CANDIDATE_K":bad})
        print("  BAD %r -> %s (应该 fail closed!)" % (bad,v))
    except ContractError:
        print("  %r -> ContractError (fail closed OK)" % bad)

print()
print("="*72); print("2) 默认行为：candidate_k=3，三个数")
q="示教器是什么"
s1=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc())
r1=s1.search(q,"TV-SYN-001")
print("  candidate_k=%s n_candidates=%s n_citations=%s resolved=%s" % (
    r1.get("candidate_k"),r1.get("n_candidates"),r1.get("n_citations"),r1.get("resolved")))
print("  citations:",[c["chunk_id"] for c in r1["citations"]])

print()
print("="*72); print("3) candidate_k=10：候选变多，引用由判据决定")
s2=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc(),
                         candidate_k=10)
r2=s2.search(q,"TV-SYN-001")
print("  candidate_k=%s n_candidates=%s n_citations=%s resolved=%s" % (
    r2.get("candidate_k"),r2.get("n_candidates"),r2.get("n_citations"),r2.get("resolved")))
print("  citations:",[c["chunk_id"] for c in r2["citations"]])

print()
print("="*72); print("4) 关键：候选 10 条，引用不等于 10（不得全当答案）")
print("  n_candidates=%s vs n_citations=%s -> %s" % (
    r2.get("n_candidates"),r2.get("n_citations"),
    "OK 引用由判据决定" if r2.get("n_citations")!=r2.get("n_candidates") else "!! 引用=候选，需检查"))

print()
print("="*72); print("5) 无答案问题：候选 10 但应拒答（引用 0）")
qn="反重力推进器的功率是多少"
s3=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc(),
                         candidate_k=10)
r3=s3.search(qn,"TV-SYN-001")
print("  candidate_k=%s n_candidates=%s n_citations=%s reason=%s" % (
    r3.get("candidate_k"),r3.get("n_candidates"),r3.get("n_citations"),r3.get("reason")))
