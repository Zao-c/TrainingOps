
# -*- coding: utf-8 -*-
"""验证 candidate_k 的两条配置路径（构造参数 + 环境变量）全链路可用。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.contracts.errors import ContractError
from src.rag.source import build_rag_service
from src.rag.library_service import RealLibraryRAGService

def ctx():
    return TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R")
def sc():
    return MaterialScope(course_codes=("ELEC","ROB-OFL","RAG-V1","PLAN-918"))

print("="*72); print("路径1：构造参数 candidate_k")
for k in (None,3,5,10):
    s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc(),
                            candidate_k=k)
    r=s.search("示教器是什么","TV-SYN-001")
    print("  传入 %-4s -> self.candidate_k=%-2s n_candidates=%-2s n_citations=%s" % (
        k,s.candidate_k,r["n_candidates"],r["n_citations"]))

print()
print("="*72); print("路径2：环境变量 V2_RAG_CANDIDATE_K")
for v in (None,"3","10","7",""):
    old=os.environ.get("V2_RAG_CANDIDATE_K")
    if v is None: os.environ.pop("V2_RAG_CANDIDATE_K",None)
    else: os.environ["V2_RAG_CANDIDATE_K"]=v
    try:
        s=RealLibraryRAGService(ctx(),db_path="assets/real/library.db",material_scope=sc())
        r=s.search("示教器是什么","TV-SYN-001")
        print("  env=%-5r -> candidate_k=%-2s n_candidates=%-2s n_citations=%s" % (
            v,s.candidate_k,r["n_candidates"],r["n_citations"]))
    except ContractError as e:
        print("  env=%-5r -> ContractError (fail closed) OK" % v)
    finally:
        if old is None: os.environ.pop("V2_RAG_CANDIDATE_K",None)
        else: os.environ["V2_RAG_CANDIDATE_K"]=old

print()
print("="*72); print("路径3：build_rag_service 工厂（HTTP 层用的这条）")
for k in (None,10):
    svc=build_rag_service("library",ctx(),db_path="assets/real/library.db",
                          material_scope=sc(),query_mode="baseline",candidate_k=k)
    r=svc.search("示教器是什么","TV-SYN-001")
    print("  candidate_k=%-4s -> self=%-2s n_cand=%-2s n_cit=%s" % (
        k,svc.candidate_k,r["n_candidates"],r["n_citations"]))
