import sys; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
DB="assets/real/library.db"
ctx = TrustedContext.from_session("U-X", Role.STUDENT, "T-SYN", ["C1-SYN"], "TRC","REQ")
scope = build_scope(read_grants(DB), ["C1-SYN"])
svc = RealLibraryRAGService(ctx, db_path=DB, material_scope=scope, query_mode="baseline")

print("="*78)
print("越权面量化：子问题2 完全无证据时，整句是否仍给出「有依据」结论")
print("="*78)
good = "二极管整流滤波的原理是什么"
bad_list = ["量子纠缠焊接机的脉冲频率是多少",
            "反重力推进器的功率是多少",
            "KR 9999 TITAN 机械臂的负载参数是多少",
            "超导磁悬浮车间的安全距离是多少",
            "区块链技术的应用场景有哪些"]
leak = 0
for bad in bad_list:
    for q in (good + "？" + bad + "？", bad + "？" + good + "？"):
        res = svc.search(q, "TV-SYN-001", top_k=3)
        n = len(res["citations"])
        flag = "LEAK" if n > 0 else "refused"
        if n > 0: leak += 1
        print("  [%-7s] n=%d %-22s %s" % (flag, n, res["reason"], q[:46]))
print()
print("越权形态计数: %d / %d" % (leak, len(bad_list)*2))
print("（LEAK = 无依据子问题借用了有依据子问题的引用）")