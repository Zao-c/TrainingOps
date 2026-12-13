
# -*- coding: utf-8 -*-
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService, _scoped_sql
s=RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="baseline")
q="ISO 13849 PLd 认证要走哪些流程"
# baseline 拿到的候选
expr,_=s._query_fn(q)
con=s._connect()
sql,sp=_scoped_sql(s.material_scope)
rows=con.execute(sql,[expr,*__import__("src.library.authz",fromlist=["AUTHORIZED_ROOTS"]).AUTHORIZED_ROOTS,*sp,12]).fetchall()
rows=[dict(r) for r in rows]
probe=s._evidence_df_probe(con)
print("baseline n_cand:", len(rows))
v=RET.assess_evidence(q, rows, plan=RET.build_multipath_plan(q), corpus_df=probe)
print("baseline verdict:", v["reason"], v["code"])
cand=" ".join((str(h.get("heading") or "")+" "+str(h.get("body_text") or "")).lower() for h in rows)
bigs=[b for b in RET._bigrams(q) if RET.CJK.fullmatch(b) and RET.quality_score(b)>0]
print("content_bigrams:", bigs)
print("covered:", [b for b in bigs if b in cand])
con.close()
