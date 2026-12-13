# -*- coding: utf-8 -*-
"""round07 P2 四条纯中文虚构实体：当前 vs 修复前判定（baseline 模式，与测试同口径）。"""
import os, sys
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

DB = os.path.join(ROOT, "assets", "real", "library.db")
SCOPE = ("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")
QS = ["量子纠缠焊接机的脉冲频率是多少","超导磁悬浮车间的安全距离是多少",
      "反重力推进器的功率是多少","量子计算机的退相干时间是多少"]
for q in QS:
    for tag in ("current","pre-fix"):
        if tag == "pre-fix":
            old = RET._seam_trimmed_seg
            RET._seam_trimmed_seg = lambda seg, raw, end, df_fn, seam_df=RET.SEAM_TRIM_DF: seg
        try:
            svc = RealLibraryRAGService(
                TrustedContext.from_session("r21c-g56","student","T-SYN",["C1-SYN"],"t","r"),
                db_path=DB, material_scope=MaterialScope(course_codes=SCOPE), query_mode="baseline")
            r = svc.search(q,"TV-SYN-001",top_k=3)
            ab = r.get("rag_multipath_abstain") or {}
            print("%-26s %-9s n=%d reason=%s code=%s" % (q[:24], tag,
                  len(r.get("citations") or []), r.get("reason"), ab.get("code")))
        finally:
            if tag == "pre-fix": RET._seam_trimmed_seg = old
    v = RealLibraryRAGService(TrustedContext.from_session("u","student","T-SYN",["C1-SYN"],"t","r"),
            db_path=DB, material_scope=MaterialScope(course_codes=SCOPE))
    df = v._evidence_df_probe(v._connect())
    print("     spans:", RET.find_novel_term_spans(q, corpus_df=df), "terms:", RET.find_unknown_terms(q, corpus_df=df))
    print()
