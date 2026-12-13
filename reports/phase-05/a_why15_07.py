
# -*- coding: utf-8 -*-
"""复现合成小库上的误拒。"""
import os, sys, tempfile
sys.path.insert(0, os.getcwd())
import tests.unit.test_rag_real_default as T
from src.rag import retrieval as RET

tmp = tempfile.mkdtemp()
db = T._build(os.path.join(tmp, "library.db"), __import__("pathlib").Path(tmp))
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
ctx = T._ctx_a()
scope = MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL"))
svc = RealLibraryRAGService(ctx, db_path=db, material_scope=scope, query_mode="baseline")
q="二极管转换副本怎么理解"
r=svc.search(q,"TV-SYN-001",5)
ab=r.get("rag_multipath_abstain") or {}
print("n=%d reason=%s code=%s detail=%s" % (len(r["citations"]),r["reason"],ab.get("code"),ab.get("detail")))
print("ents=%s df=%s" % (ab.get("entities"),ab.get("entity_df")))
con=svc._connect(); probe=svc._evidence_df_probe(con)
print("novel:", RET.find_novel_term_spans(q, corpus_df=probe))
print("unknown:", RET.find_unknown_terms(q, corpus_df=probe))
print("ooc:", RET.find_out_of_corpus_entities(q, corpus_df=probe))
raw=q
for i in range(len(raw)-1):
    bg=raw[i:i+2]
    if RET.CJK.fullmatch(bg) and RET.quality_score(bg)>0:
        print("   %s=%s" % (bg,probe(bg)), end="")
print()
con.close()
