
# -*- coding: utf-8 -*-
"""验证 A 组是否真正生效：candidate_k=10 + answer_citation_k=10。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.contracts.errors import ContractError
from src.rag.library_service import (RealLibraryRAGService, resolve_answer_citation_k,
                                     DEFAULT_ANSWER_CITATION_K, VALID_ANSWER_CITATION_KS)
def ctx():
    return TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R")
def sc():
    return MaterialScope(course_codes=("ELEC","ROB-OFL","RAG-V1","PLAN-918"))

print("="*72); print("1) resolve_answer_citation_k")
print("  默认:",resolve_answer_citation_k(None,env={}))
print("  env=10:",resolve_answer_citation_k(None,env={"V2_RAG_ANSWER_CITATION_K":"10"}))
print("  构造=5:",resolve_answer_citation_k(5,env={"V2_RAG_ANSWER_CITATION_K":"10"}))
for bad in ("","abc","7","10 ","0"):
    try:
        v=resolve_answer_citation_k(None,env={"V2_RAG_ANSWER_CITATION_K":bad})
        print("  BAD %r -> %s" % (bad,v))
    except ContractError:
        print("  %r -> ContractError OK" % bad)

print()
print("="*72); print("2) 四组合的三个数（示教器是什么）")
for ck,ak,label in ((3,3,"BASE"),(10,3,"A(旧,引用仍3)"),(10,10,"A(新,引用10)"),
                    (5,5,"k=5/ak=5")):
    s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc(),
                            candidate_k=ck,answer_citation_k=ak)
    r=s.search("示教器是什么","TV-SYN-001")
    print("  %-16s candidate_k=%-2s answer_k=%-2s n_cand=%-2s n_cit=%-2s" % (
        label,r["candidate_k"],r["answer_citation_k"],
        r["n_candidates"],r["n_citations"]))
