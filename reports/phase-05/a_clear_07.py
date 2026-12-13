
# -*- coding: utf-8 -*-
"""清空 NO_ANSWER_MARKERS 后的拒答实验（强证据：拒答不依赖硬编码词表）。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

def svc(mode="multipath"):
    return RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode=mode)

QS=["量子纠缠焊接机的脉冲频率是多少","贝尔不等式实验在本课程哪一页讲的",
    "股票K线图怎么分析","核磁共振的原理","5G基站的建设成本","区块链技术的应用"]

print("原词表:", RET.NO_ANSWER_MARKERS)
print("="*72)
print("A 组：保留原词表")
print("="*72)
for q in QS:
    r=svc().search(q,"TV-SYN-001",3); ab=r.get("rag_multipath_abstain") or {}
    print("  n=%d %-26s %-26s | %s" % (len(r["citations"]),r["reason"],ab.get("code"),q))

# 清空词表（仅进程内，不改文件）
RET.NO_ANSWER_MARKERS = ()
import src.rag.library_service as LS
print("="*72)
print("B 组：NO_ANSWER_MARKERS 已清空 ->", RET.NO_ANSWER_MARKERS)
print("="*72)
for q in QS:
    r=svc().search(q,"TV-SYN-001",3); ab=r.get("rag_multipath_abstain") or {}
    print("  n=%d %-26s %-26s | %s" % (len(r["citations"]),r["reason"],ab.get("code"),q))
