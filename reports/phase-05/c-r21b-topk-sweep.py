import sys, json; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.rag import CourseRAGService, build_syn_index
DB="assets/real/library.db"
grants = read_grants(DB)
d = json.load(open("reports/phase-01/round21-b-evidence-raw.json", encoding="utf-8"))
noans = [r for r in d["rows"] if not r.get("answerable")]
cache = {}
def svc_for(ident):
    key = tuple(ident)
    if key in cache: return cache[key]
    ctx = TrustedContext.from_session("eval-r21c", Role.STUDENT, "T-SYN", list(key), "t", "r")
    sc = build_scope(grants, list(key))
    tv = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
    cache[key] = (RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline"), tv)
    return cache[key]
print("="*88)
print("独立复现：无答案误答数随 top_k 的变化（含 top_k=10/20，验证 A 的『恒 65.71%』）")
print("="*88)
res = {}
for k in (3, 5, 10, 20):
    fa = 0; fa_list = []
    for r in noans:
        svc, tv = svc_for(r["identity"])
        n = len((svc.search(r["sub_query"], tv, top_k=k) or {}).get("citations") or [])
        if n > 0:
            fa += 1; fa_list.append((r["sample_id"], r["sub_id"]))
    res[k] = fa_list
    print("  top_k=%-3d 误答 = %2d / %d = %.4f" % (k, fa, len(noans), fa/len(noans)))
print()
print("=== 各 top_k 之间是否有样本判定翻转 ===")
base_set = set(res[3])
for k in (5, 10, 20):
    cur = set(res[k])
    added = cur - base_set
    removed = base_set - cur
    print("  top_k=3 vs %-2d: 新增误答=%d, 变为拒答=%d" % (k, len(added), len(removed)))
    if added: print("     新增:", sorted(added)[:5])
    if removed: print("     变拒:", sorted(removed)[:5])