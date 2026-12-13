
# -*- coding: utf-8 -*-
import os, sys, tempfile, pathlib
sys.path.insert(0, os.getcwd())
import tests.unit.test_rag_real_default as T
from src.authz import MaterialScope
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService
tmp=tempfile.mkdtemp()
db=T._build(os.path.join(tmp,"library.db"), pathlib.Path(tmp))
svc=RealLibraryRAGService(T._ctx_a(), db_path=db,
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="baseline")
con=svc._connect(); probe=svc._evidence_df_probe(con)
q="二极管转换副本怎么理解"
print("novel:", RET.find_novel_term_spans(q, corpus_df=probe))
print("unknown:", RET.find_unknown_terms(q, corpus_df=probe))
print("ooc:", RET.find_out_of_corpus_entities(q, corpus_df=probe))
# 语料规模
n=con.execute("select count(*) from contexts").fetchone()[0]
print("contexts:", n)
r=svc.search(q,"TV-SYN-001",5)
print("n=%d %s %s" % (len(r["citations"]),r["reason"],(r.get("rag_multipath_abstain") or {}).get("code")))
con.close()
