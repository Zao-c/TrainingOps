# -*- coding: utf-8 -*-
"""确认这 2 条安全样本在修复前的判定，定位是 stop-char 还是接缝阈值问题。"""
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

DB = os.path.join(ROOT, "assets", "real", "library.db")
SCOPE = ("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")
for q in ["量子计算机的退相干时间是多少","超导磁悬浮车间的安全距离是多少",
          "反重力推进器的功率是多少","液氮杜瓦瓶的真空度低于多少要返厂检漏"]:
    for tag in ("current","pre-fix"):
        svc = RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
            db_path=DB, material_scope=MaterialScope(course_codes=SCOPE))
        if tag == "pre-fix":
            old = RET._seam_trimmed_seg
            RET._seam_trimmed_seg = lambda seg, raw, end, df_fn, seam_df=RET.SEAM_TRIM_DF: seg
        try:
            r = svc.search(q,"TV-SYN-001",top_k=None)
            ab = r.get("rag_multipath_abstain") or {}
            print("%-28s %-9s n=%d abstain=%s code=%s" % (q[:26], tag, len(r.get("citations") or []),
                  ab.get("abstain"), ab.get("code")))
        finally:
            if tag == "pre-fix": RET._seam_trimmed_seg = old
    svc2 = RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path=DB, material_scope=MaterialScope(course_codes=SCOPE))
    df = svc2._evidence_df_probe(svc2._connect())
    print("   spans:", RET.find_novel_term_spans(q, corpus_df=df), "| terms:", RET.find_unknown_terms(q, corpus_df=df))
    print()
