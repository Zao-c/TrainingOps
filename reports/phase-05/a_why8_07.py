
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
for q in ["报警码 10036 是什么意思","股票K线图怎么分析","9V 电源点亮 LED 压降按多少算"]:
    print("="*60); print(q)
    print("  novel:", RET.find_novel_term_spans(q, corpus_df=probe))
    print("  ooc:", RET.find_out_of_corpus_entities(q, corpus_df=probe))
    print("  hard:", RET.extract_hard_entities(q))
    raw=q
    for i in range(len(raw)-1):
        bg=raw[i:i+2]
        mark=""
        if RET.CJK.fullmatch(bg) and RET.quality_score(bg)>0:
            mark="df=%s" % probe(bg)
        elif any(RET.ASCII_WORD.match(ch) for ch in bg):
            mark="ASCII-MIX -> 我标记为稀有"
        print("   pair[%d]=%r %s" % (i,bg,mark))
con.close()
