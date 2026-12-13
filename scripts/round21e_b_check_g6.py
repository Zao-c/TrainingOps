# -*- coding: utf-8 -*-
"""G6 基线取证（简版）：直接复用 A/B 结论 + 列出当前仍误拒的 1 条。"""
import os, sys, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from src.authz import MaterialScope
from src.contracts import TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval import runner

DB = os.path.join(ROOT, "assets", "real", "library.db")
rows = [json.loads(l) for l in open(os.path.join(ROOT,"evaluations","round20","round20_multi_question.jsonl"), encoding="utf-8") if l.strip()]
subs=[]
for r in rows:
    for s in r["subs"]:
        subs.append({"identity": tuple(r["identity"]), "q": s["sub_query"],
                     "answerable": bool(s["expected_answerable"])})
grants = runner.read_grants(DB)
from src.rag import CourseRAGService, build_syn_index
svcs={}; fa=0; rej=[]
for s in subs:
    k=s["identity"]
    if k not in svcs:
        sc=runner.build_scope(grants, list(k))
        ctx=TrustedContext.from_session("r21c-g56","student","T-SYN",list(k),"t","r")
        tv=sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
        svcs[k]=(RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline"), tv)
    svc,tv=svcs[k]
    res=svc.search(s["q"], tv, top_k=3)
    cits=list((res or {}).get("citations") or [])
    if s["answerable"]:
        if not cits: rej.append(s["q"])
    elif cits: fa+=1
print("当前 baseline: 误答=%d 误拒=%d" % (fa, len(rej)))
for q in rej: print("   仍误拒:", q)
