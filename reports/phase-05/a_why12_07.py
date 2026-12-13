
# -*- coding: utf-8 -*-
"""用真实学生 scope 复现 10036 误拒。"""
import os, sys
sys.path.insert(0, os.getcwd())
from src.api.app import DEMO_SESSIONS
from src.authz import resolve_material_scope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService
import src.api.app as app_def

s = DEMO_SESSIONS["demo-student-a"]
ctx = TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                  s["class_scope_ids"], "T", "R")
with app_def.Session() as ss:
    scope = resolve_material_scope(ss, ctx)
print("scope:", getattr(scope,"course_codes",None), "docs:", len(getattr(scope,"doc_ids",()) or ()))
svc = RealLibraryRAGService(ctx, "assets/real/library.db", material_scope=scope, query_mode="multipath")
con = svc._connect(); probe = svc._evidence_df_probe(con)
for e in ["10036","7a3f","9v","led"]:
    print("  df(%s)=%s" % (e, probe(e)))
for q in ["报警码 10036 是什么意思","9V 电源点亮 LED 压降按多少算","示教器是什么"]:
    r=svc.search(q,"TV-SYN-001",3); ab=r.get("rag_multipath_abstain") or {}
    print("  n=%d %-24s %-26s | %s" % (len(r["citations"]),r["reason"],ab.get("code"),q))
    print("     ents=%s df=%s" % (ab.get("entities"),ab.get("entity_df")))
con.close()
