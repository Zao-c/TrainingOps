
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
for q in ["KR 1000 titan 这款重载机器人的第七轴怎么配置",
          "量子纠缠的贝尔不等式实验在本课程哪一页讲的",
          "ALM-9999 这个故障号的处理步骤"]:
    print("="*60); print(q)
    print("  hard:", RET.extract_hard_entities(q))
    print("  terms:", RET.find_unknown_terms(q, corpus_df=probe))
    print("  anchors:", RET.find_anchors(q))
    for e in RET.extract_hard_entities(q):
        print("   df(%s)=%s" % (e, probe(e)))
    for t in ["量子","子纠","纠缠","贝尔","尔不","不等","titan","kr","1000"]:
        print("   df(%s)=%s" % (t, probe(t)))
con.close()
