
# -*- coding: utf-8 -*-
"""区分：这些误判是连接词污染，还是 Round 19 判据本身的能力边界？"""
import json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

def svc():
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode="multipath")

s=svc()
CASES=[
 "这台机器人控制柜的 EtherCAT 从站数量上限是多少？",
 "实验室那台示波器的带宽和采样率是多少？",
 "KUKA 的 KR HX 系列手腕允许最大扭矩是多少牛米？",
 "教学督导对这门课的听课评价结论是什么？",
]
for q in CASES:
    r=s.search(q,"TV-SYN-001",3); ab=r.get("rag_multipath_abstain") or {}
    print("n=%d %-26s %-26s | %s" % (len(r["citations"]),r["reason"],ab.get("code"),q))
    print("   ents=%s df=%s unknown=%s novel=%s" % (
        ab.get("entities"),ab.get("entity_df"),ab.get("unknown_terms"),
        str(ab.get("detail"))[:40]))
