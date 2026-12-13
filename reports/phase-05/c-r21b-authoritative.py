import sys, json; sys.path.insert(0,".")
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService
from src.contracts import Role, TrustedContext
from src.rag import CourseRAGService, build_syn_index
DB="assets/real/library.db"
DATA="evaluations/round20/round20_multi_question.jsonl"
rows = [json.loads(l) for l in open(DATA, encoding="utf-8") if l.strip()]
subs = []
for r in rows:
    for s in r["subs"]:
        subs.append({"sample_id": r["id"], "sub_id": s["sub_id"], "sub_query": s["sub_query"],
                     "answerable": s["expected_answerable"], "identity": r["identity"],
                     "expected": s["expected_evidence"] or []})
grants = runner.read_grants(DB)
cache = {}
def svc_for(ident):
    key = tuple(ident)
    if key in cache: return cache[key]
    sc = runner.build_scope(grants, list(key))
    ctx = TrustedContext.from_session("auth-r21b", Role.STUDENT, "T-SYN", list(key), "t", "r")
    tv = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
    cache[key] = (RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline"), tv)
    return cache[key]
print("="*84)
print("权威基准：用真实服务跑 BASE(top_k=3) / A5(top_k=5) / A(top_k=10)")
print("（不经 B 的 experiments 包装，直接用 src 的 search()）")
print("="*84)
for k in (3, 5, 10):
    noa_fa = 0; noa_total = 0
    ans_hit = 0; ans_rej = 0; ans_total = 0
    for s in subs:
        svc, tv = svc_for(s["identity"])
        res = svc.search(s["sub_query"], tv, top_k=k)
        cits = list(res.get("citations") or [])
        ids = {c.get("chunk_id") for c in cits}
        exp = set(s["expected"])
        if s["answerable"]:
            ans_total += 1
            if exp & ids: ans_hit += 1
            if not cits: ans_rej += 1
        else:
            noa_total += 1
            if cits: noa_fa += 1
    print()
    print("top_k=%-2d:" % k)
    print("  有答案: GT命中 %d/%d (%.2f%%)  误拒 %d/%d (%.2f%%)" % (
        ans_hit, ans_total, 100.0*ans_hit/ans_total, ans_rej, ans_total, 100.0*ans_rej/ans_total))
    print("  无答案: 误答 %d/%d (%.2f%%)" % (noa_fa, noa_total, 100.0*noa_fa/noa_total))