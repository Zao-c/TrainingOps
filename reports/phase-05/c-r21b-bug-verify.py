import sys, json, os; sys.path.insert(0,".")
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
print("="*88)
print("独立验证 Lead 指出的缺陷：search() 已过滤，B 又对空列表判一次")
print("="*88)
print("判据：若 search() 返回 citations=0 但 rag_multipath_abstain.n_hits>0，")
print("      说明原始候选被服务层判据清空 -> 后续 assess([]) 必然 NO_CANDIDATES")
print()
bug = 0; checked = 0; samples = []
for s in subs:
    svc, tv = svc_for(s["identity"])
    res = svc.search(s["sub_query"], tv, top_k=3)
    cits = list(res.get("citations") or [])
    obs = res.get("rag_multipath_abstain") or {}
    n_hits = obs.get("n_hits")
    checked += 1
    if len(cits) == 0 and isinstance(n_hits, int) and n_hits > 0:
        bug += 1
        if len(samples) < 6:
            samples.append((s["sample_id"], s["sub_id"], n_hits, obs.get("code"), s["sub_query"][:34]))
print("检查子问题数 = %d" % checked)
print("**search() 返回 0 引用但原始候选 > 0 的样本数 = %d**" % bug)
print()
for x in samples:
    print("  %s/%s  n_hits=%d code=%s  %s" % x)