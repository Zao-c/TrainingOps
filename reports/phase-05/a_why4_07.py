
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
for t in ["反重","重力","力推","推进","进器","推进器","反重力","反重力推进器","重力推进器"]:
    print("%-14s df=%s" % (t, probe(t)))
print("ooc:", RET.find_out_of_corpus_entities("反重力推进器的功率是多少", corpus_df=probe))
print("unknown:", RET.find_unknown_terms("反重力推进器的功率是多少", corpus_df=probe))
con.close()
