
# -*- coding: utf-8 -*-
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService
s=RealLibraryRAGService(TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
con=s._connect(); probe=s._evidence_df_probe(con)
q="实验课上分几组、各担任什么角色？测电压和测电流时表笔应该怎么接？"
print("unknown_terms:", RET.find_unknown_terms(q, corpus_df=probe))
print("novel:", RET.find_novel_term_spans(q, corpus_df=probe))
print("ooc:", RET.find_out_of_corpus_entities(q, corpus_df=probe))
print("first CJK run:", RET.CJK.search(q).group(0) if RET.CJK.search(q) else None)
raw=q
for i in range(len(raw)-1):
    bg=raw[i:i+2]
    if RET.CJK.fullmatch(bg) and RET.quality_score(bg)>0:
        print("  %s=%s" % (bg,probe(bg)), end="")
print()
con.close()
