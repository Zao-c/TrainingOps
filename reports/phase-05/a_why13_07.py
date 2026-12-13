
# -*- coding: utf-8 -*-
"""用真实学生 scope（经 V2Application）复现 10036 判定。"""
import os, sys, time
sys.path.insert(0, os.getcwd())
os.environ["V2_LIBRARY_DB"] = os.path.abspath("assets/real/library.db")
EV = os.path.join(os.getcwd(), "reports", "phase-05", "test-evidence")
os.makedirs(EV, exist_ok=True)
from src.api.app import V2Application, DEMO_SESSIONS
from src.authz import resolve_material_scope
from src.contracts import TrustedContext
from src.rag import retrieval as RET
from src.rag.library_service import RealLibraryRAGService

stamp = "dbg-%d" % int(time.time()*1000)
app = V2Application(os.path.join(EV, stamp+".db"), os.path.join(EV, stamp+"-ckpt.db"),
                    os.path.join(EV, stamp+"-trace.jsonl"), rag_query_mode="multipath")
s = DEMO_SESSIONS["demo-student-a"]
ctx = TrustedContext.from_session(s["user_id"], s["role"], "TENANT-SYN",
                                  s["class_scope_ids"], "T", "R")
with app.Session() as ss:
    scope = resolve_material_scope(ss, ctx)
print("scope course_codes:", getattr(scope,"course_codes",None))
print("scope doc_ids:", len(getattr(scope,"doc_ids",()) or ()))
svc = RealLibraryRAGService(ctx, os.path.abspath("assets/real/library.db"),
                            material_scope=scope, query_mode="multipath")
con = svc._connect(); probe = svc._evidence_df_probe(con)
for e in ["10036","7a3f","9v","led","报警"]:
    print("  df(%s)=%s" % (e, probe(e)))
for q in ["报警码 10036 是什么意思","9V 电源点亮 LED 压降按多少算","示教器是什么"]:
    r=svc.search(q,"TV-SYN-001",3); ab=r.get("rag_multipath_abstain") or {}
    print("  n=%d %-26s %-26s | %s" % (len(r["citations"]),r["reason"],ab.get("code"),q))
    print("     ents=%s df=%s novel_spans_detail=%s" % (
        ab.get("entities"),ab.get("entity_df"),str(ab.get("detail"))[:50]))
con.close()
