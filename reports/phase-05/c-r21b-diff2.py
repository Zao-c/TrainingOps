import sys, json; sys.path.insert(0,".")
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService
from src.contracts import Role, TrustedContext
from src.rag import CourseRAGService, build_syn_index
DB="assets/real/library.db"
grants = runner.read_grants(DB)
d1 = json.load(open("reports/phase-01/round21b-b-ablation-raw.json", encoding="utf-8"))
d2 = json.load(open("reports/phase-01/round21-b-evidence-raw.json", encoding="utf-8"))
cache = {}
def svc_for(ident):
    key = tuple(ident)
    if key in cache: return cache[key]
    sc = runner.build_scope(grants, list(key))
    ctx = TrustedContext.from_session("rev", Role.STUDENT, "T-SYN", list(key), "t", "r")
    tv = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
    cache[key] = (RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline"), tv)
    return cache[key]
print("="*84)
print("逐条核实 2 条差异：谁对？我直接跑真实服务（top_k=5）")
print("="*84)
TARGETS = [("R20-D-026","S2"), ("R20-D-046","S1")]
a5 = {(r["sample_id"], r["sub_id"]): r for r in d1["variants"]["A5"]["rows"]}
raw = {(r["sample_id"], r["sub_id"]): r for r in d2["rows"]}
for k in TARGETS:
    a = a5.get(k); b = raw.get(k)
    print()
    print("  %s/%s" % k)
    print("    sub_query: %s" % (a or b).get("sub_query"))
    print("    identity : %s" % (a or b).get("identity"))
    print("    ablation A5 : n_raw=%s n_out=%s abstain=%s code=%s" % (
        a.get("n_raw"), a.get("n_out"), a.get("abstain"), a.get("code")))
    print("    raw JSON    : n_cit=%s reason=%s" % (b.get("n_cit"), b.get("reason")))
    # 我实测
    svc, tv = svc_for((a or b)["identity"])
    res = svc.search((a or b)["sub_query"], tv, top_k=5)
    obs = res.get("rag_multipath_abstain") or {}
    print("    **我实测 top_k=5**: n_cit=%d reason=%s code=%s n_hits=%s" % (
        len(res.get("citations") or []), res.get("reason"), obs.get("code"), obs.get("n_hits")))