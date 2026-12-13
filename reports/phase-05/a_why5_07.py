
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
QS=["量子纠缠焊接机的脉冲频率是多少","贝尔不等式实验在本课程哪一页讲的",
    "股票K线图怎么分析","区块链技术的应用","核磁共振的原理","5G基站的建设成本"]
for q in QS:
    print("="*70); print(q)
    print("  ooc:", RET.find_out_of_corpus_entities(q, corpus_df=probe))
    print("  unknown:", RET.find_unknown_terms(q, corpus_df=probe))
    print("  model:", RET.extract_model_phrases(q))
    print("  hard:", RET.extract_hard_entities(q))
    raw=str(q)
    print("  bigram DF:")
    seen=set()
    for i in range(len(raw)-1):
        bg=raw[i:i+2]
        if not RET.CJK.fullmatch(bg) or RET.quality_score(bg)<=0 or bg in seen: continue
        seen.add(bg); print("     %s=%s" % (bg, probe(bg)), end="")
    print()
con.close()
