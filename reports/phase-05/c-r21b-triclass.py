import sys, json; sys.path.insert(0,".")
sys.path.insert(0, "experiments/round21b")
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
    ctx = TrustedContext.from_session("rev-r21b", Role.STUDENT, "T-SYN", list(key), "t", "r")
    tv = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
    cache[key] = (RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline"), tv)
    return cache[key]

def classify(top_k):
    """三分类：a)召回未命中 b)召回命中但被拒 c)正确"""
    A=[];B=[];C=[]
    for s in subs:
        if not s["answerable"]: continue
        svc, tv = svc_for(s["identity"])
        res = svc.search(s["sub_query"], tv, top_k=top_k)
        cits = list(res.get("citations") or [])
        ids = {c.get("chunk_id") for c in cits}
        exp = set(s["expected"])
        gt = bool(exp & ids) if exp else False
        obs = res.get("rag_multipath_abstain") or {}
        raw_hits = obs.get("n_hits") or 0
        if not cits:
            # 被拒（可能是判据拦的）
            B.append((s["sample_id"], s["sub_id"], raw_hits, obs.get("code")))
        elif gt:
            C.append((s["sample_id"], s["sub_id"]))
        else:
            A.append((s["sample_id"], s["sub_id"], len(cits)))
    return A,B,C

print("="*88)
print("有答案 69 条的三分类（用当前 src 行为，top_k=3 / top_k=10）")
print("="*88)
for k in (3, 10):
    A,B,C = classify(k)
    print()
    print("top_k=%d:" % k)
    print("  a) 召回未命中（有引用但无 GT）    = %d" % len(A))
    print("  b) 被拒（无引用，可能判据误杀）    = %d" % len(B))
    print("  c) 正确（有引用且 GT 命中）        = %d" % len(C))
    print("  合计 = %d / 69" % (len(A)+len(B)+len(C)))
    if k == 3:
        print()
        print("  b 类明细（这些是「召回可能命中但被拒」的候选）:")
        for x in B[:15]:
            print("     %s/%s raw_hits=%d code=%s" % x)