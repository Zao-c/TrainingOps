
# -*- coding: utf-8 -*-
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService
s=RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="baseline")
con=s._connect(); probe=s._evidence_df_probe(con)
for q in ["二极管 限流电阻 9V","二极管转换副本怎么理解"]:
    print("="*64); print(q)
    r=s.search(q,"TV-SYN-001",5); ab=r.get("rag_multipath_abstain") or {}
    print("  n=%d %s %s detail=%s" % (len(r["citations"]),r["reason"],ab.get("code"),ab.get("detail")))
    print("  ents=%s df=%s" % (ab.get("entities"),ab.get("entity_df")))
    print("  novel:", RET.find_novel_term_spans(q, corpus_df=probe))
    print("  unknown:", RET.find_unknown_terms(q, corpus_df=probe))
    print("  ooc:", RET.find_out_of_corpus_entities(q, corpus_df=probe))
    raw=q
    for i in range(len(raw)-1):
        bg=raw[i:i+2]
        if RET.CJK.fullmatch(bg) and RET.quality_score(bg)>0:
            print("    %s=%s" % (bg,probe(bg)), end="")
    print()
con.close()
