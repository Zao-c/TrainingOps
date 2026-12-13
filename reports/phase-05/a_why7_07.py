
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
    query_mode="multipath")
con=s._connect(); probe=s._evidence_df_probe(con)
q="股票K线图怎么分析"
print("novel:", RET.find_novel_term_spans(q, corpus_df=probe))
print("ooc:", RET.find_out_of_corpus_entities(q, corpus_df=probe))
for t in ["股票","票k","k线","线图","怎么","分析","k"]:
    print("  %-5s df=%s" % (t, probe(t)))
raw=q
for i in range(len(raw)-1):
    print("  pair[%d]=%r" % (i, raw[i:i+2]))
con.close()
