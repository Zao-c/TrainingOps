
# -*- coding: utf-8 -*-
import json, os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService
from src.library.authz import AUTHORIZED_ROOTS
from src.library.search import scope_conditions

s=RealLibraryRAGService(
    TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
    db_path="assets/real/library.db",
    material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
    query_mode="multipath")
q="液氮杜瓦瓶的真空度低于多少要返厂检漏"
con=s._connect()
probe=s._evidence_df_probe(con)
print("DF 探针：")
for t in ["液氮","氮杜","杜瓦","瓦瓶","瓶的","真空","空度","度低","低于","于多","多少","少要","要返","返厂","厂检","检漏"]:
    print("  ", t, probe(t))
print("未知术语:", RET.find_unknown_terms(q, corpus_df=probe))
print("硬实体:", RET.extract_hard_entities(q))
con.close()
