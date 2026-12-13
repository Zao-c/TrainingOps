import sys, json, os; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
from src.rag import CourseRAGService, build_syn_index
DB="assets/real/library.db"
grants = read_grants(DB)
d = json.load(open("reports/phase-01/round21-b-evidence-raw.json", encoding="utf-8"))
rows = d["rows"]
noans = [r for r in rows if not r.get("answerable")]
# 按 identity 建服务
cache = {}
def svc_for(ident):
    key = tuple(ident)
    if key in cache: return cache[key]
    ctx = TrustedContext.from_session("eval-r21b", Role.STUDENT, "T-SYN", list(key), "t", "r")
    sc = build_scope(grants, list(key))
    tv = sorted(CourseRAGService(build_syn_index(), ctx).derive_allowed_task_versions())[0]
    s = RealLibraryRAGService(ctx, db_path=DB, material_scope=sc, query_mode="baseline")
    cache[key] = (s, tv)
    return cache[key]
print("="*84)
print("独立重跑：同一批 35 条无答案样本，分别在 top_k=3 与 top_k=5 下的引用数")
print("="*84)
diff = []
k3_fa = k5_fa = 0
for r in noans:
    svc, tv = svc_for(r["identity"])
    q = r["sub_query"]
    n3 = len((svc.search(q, tv, top_k=3) or {}).get("citations") or [])
    n5 = len((svc.search(q, tv, top_k=5) or {}).get("citations") or [])
    if n3 > 0: k3_fa += 1
    if n5 > 0: k5_fa += 1
    if (n3 > 0) != (n5 > 0):
        diff.append((r["sample_id"], r["sub_id"], q, n3, n5))
print()
print("[top_k=3] 误答 = %d / %d" % (k3_fa, len(noans)))
print("[top_k=5] 误答 = %d / %d" % (k5_fa, len(noans)))
print()
print("=== 判定不同的样本（这就是 22 vs 23 的差异来源）===")
if not diff:
    print("  （无差异 —— 说明 22 vs 23 不是 top_k 造成的，需另找原因）")
for sid, sub, q, n3, n5 in diff:
    print("  %s/%s  top_k=3 -> n=%d, top_k=5 -> n=%d" % (sid, sub, n3, n5))
    print("     %s" % q[:60])