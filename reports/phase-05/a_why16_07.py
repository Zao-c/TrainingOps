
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
for q in ["把队首件移出队列，和暂停队列线性运动，对集合里其余工件分别有什么影响？",
          "数控车床的对刀步骤和刀补怎么设置？"]:
    print("="*70); print(q)
    print("  novel:", RET.find_novel_term_spans(q, corpus_df=probe))
    m=RET.CJK.search(q); print("  first CJK run:", q[m.start():m.end()] if m else None)
    raw=q
    for i in range(len(raw)-1):
        bg=raw[i:i+2]
        cl=RET.CJK.fullmatch(bg[0]) is not None; cr=RET.CJK.fullmatch(bg[1]) is not None
        if cl and cr and RET.quality_score(bg)>0:
            print("   %s=%s" % (bg,probe(bg)), end="")
    print()
con.close()
