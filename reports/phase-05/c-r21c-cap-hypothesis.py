import sys, json; sys.path.insert(0, ".")
from src.contracts import Role, TrustedContext
from src.rag.eval import runner
from src.rag.library_service import RealLibraryRAGService
from src.rag import CourseRAGService, build_syn_index
import src.rag.library_service as LS
DB = "assets/real/library.db"
grants = runner.read_grants(DB)
rows = [json.loads(l) for l in open("evaluations/round20/round20_multi_question.jsonl", encoding="utf-8") if l.strip()]
subs = []
for r in rows:
    for s in r["subs"]:
        subs.append({"identity": tuple(r["identity"]), "q": s["sub_query"],
                     "answerable": s["expected_answerable"],
                     "expected": s["expected_evidence"] or []})
cache = {}
def svc_tv(key):
    if key in cache: return cache[key]
    sc = runner.build_scope(grants, list(key))
    ctx = TrustedContext.from_session("t", Role.STUDENT, "T-SYN", list(key), "t", "r")
    tv = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
    cache[key] = (RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline"), tv)
    return cache[key]

def measure(k, cap):
    """cap = ANSWER_CITATION_K 的值（临时改模块常量模拟）"""
    orig = LS.ANSWER_CITATION_K
    LS.ANSWER_CITATION_K = cap
    try:
        hit = 0; total = 0
        for s in subs:
            if not s["answerable"]: continue
            total += 1
            svc, tv = svc_tv(s["identity"])
            res = svc.search(s["q"], tv, top_k=k)
            ids = {c.get("chunk_id") for c in (res.get("citations") or [])}
            if set(s["expected"]) & ids: hit += 1
        return hit, total
    finally:
        LS.ANSWER_CITATION_K = orig

print("=" * 76)
print("验证假设：解除引用截断后，top_k=10 是否真能提升 GT 命中")
print("=" * 76)
print()
print("%-8s %-10s %-16s %s" % ("top_k", "citation_cap", "GT命中", "说明"))
print("-" * 76)
for k, cap, note in ((3, 3, "当前 BASE"), (10, 3, "当前 A（被截断）"),
                     (3, 10, "对照组"), (10, 10, "解除截断后的 A")):
    hit, total = measure(k, cap)
    print("%-8d %-10d %-16s %s" % (k, cap, "%d/%d = %.4f" % (hit, total, hit/total), note))