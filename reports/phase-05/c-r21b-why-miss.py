import sys, json; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.rag import CourseRAGService, build_syn_index, retrieval as RET
from src.library.search import _fts_query
DB="assets/real/library.db"
grants = read_grants(DB)
d = json.load(open("reports/phase-01/round21-b-evidence-raw.json", encoding="utf-8"))
idx = {(r["sample_id"], r["sub_id"]): r for r in d["rows"]}
def svc_for(ident):
    key = tuple(ident)
    ctx = TrustedContext.from_session("eval-r21c", Role.STUDENT, "T-SYN", list(key), "t", "r")
    sc = build_scope(grants, list(key))
    tv = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
    return RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline"), tv
print("="*88)
print("为什么 3 条反例检索不到：FTS 表达式与候选数诊断")
print("="*88)
for sid, sub in [("R20-D-028","S1"), ("R20-D-023","S2")]:
    r = idx[(sid, sub)]
    q = r["sub_query"]
    svc, tv = svc_for(r["identity"])
    print()
    print("  %s/%s  identity=%s" % (sid, sub, r["identity"]))
    print("    Q: %s" % q)
    expr, toks = _fts_query(q)
    print("    baseline expr : %s" % (expr or "(空)"))
    print("    tokens        : %s" % (toks,))
    plan = RET.build_multipath_plan(q)
    for route in plan["routes"]:
        print("    route %-14s abstain=%-5s expr=%s" % (route["name"], route["abstain"], (route["expr"] or "(空)")[:76]))
    res = svc.search(q, tv, top_k=5)
    print("    -> n_cit=%d reason=%s" % (len(res["citations"]), res["reason"]))