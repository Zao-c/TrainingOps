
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
for q in ["PLC 与机器人的通讯方式","数控车床的对刀步骤和刀补怎么设置？",
          "节点上流入流出那档子事，老师管它叫啥定理、式子怎么来的？"]:
    print("="*60); print(q)
    print(" novel:", RET.find_novel_term_spans(q, corpus_df=probe))
    raw=str(q)
    for i in range(len(raw)-1):
        bg=raw[i:i+2]
        if RET.CJK.fullmatch(bg) and RET.quality_score(bg)>0:
            print("   %s df=%s" % (bg, probe(bg)), end="")
    print()
con.close()
