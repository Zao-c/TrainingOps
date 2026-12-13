
# -*- coding: utf-8 -*-
"""复跑 R20-D-046/S1，确认 A 与 B 谁对。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
q="KRL 语言里声明全局变量要用哪个关键字？"
for k in (3,5,20):
    s=RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode="baseline")
    r=s.search(q,"TV-SYN-001",top_k=k)
    ab=r.get("rag_multipath_abstain") or {}
    print("top_k=%-2d n=%d resolved=%s reason=%-24s abstain=%s code=%s" % (
        k,len(r["citations"]),r["resolved"],r["reason"],ab.get("abstain"),ab.get("code")))
    for c in r["citations"][:3]: print("     ",c["chunk_id"])
