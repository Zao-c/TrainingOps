
# -*- coding: utf-8 -*-
import os, sys
sys.path.insert(0, os.getcwd())
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService
for mode in ("multipath","baseline"):
    s=RealLibraryRAGService(
        TrustedContext.from_session("u","student","TENANT-SYN",["C1-SYN"],"T","R"),
        db_path="assets/real/library.db",
        material_scope=MaterialScope(course_codes=("ELEC","RAG-V1","ROB-OP","PLAN-918","ROB-OFL")),
        query_mode=mode)
    print("="*60); print("MODE",mode)
    for q in ["报警码 10036 是什么意思","9V 电源点亮 LED 压降按多少算","轨迹规划 碰撞检测"]:
        r=s.search(q,"TV-SYN-001",3)
        ab=r.get("rag_multipath_abstain") or {}
        print("  n=%d %-24s %-28s detail=%s" % (len(r["citations"]),r["reason"],ab.get("code"),
              str(ab.get("detail"))[:60]))
        print("     ents=%s df=%s terms=%s" % (ab.get("entities"),ab.get("entity_df"),ab.get("unknown_terms")))
