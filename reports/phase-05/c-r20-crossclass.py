import sys; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
DB="assets/real/library.db"

def svc_for(cls, mode="baseline"):
    ctx = TrustedContext.from_session("U-X", Role.STUDENT, "T-SYN", [cls], "TRC","REQ")
    return RealLibraryRAGService(ctx, db_path=DB,
                                 material_scope=build_scope(read_grants(DB), [cls]),
                                 query_mode=mode)

print("="*78)
print("跨班越权面：子问题1 本班有证据 + 子问题2 是其他班独占课程")
print("="*78)
c1 = svc_for("C1-SYN")
cases = [
  "二极管整流滤波的原理是什么？工业机器人操作与编程的示教器项目怎么做？",
  "示教器是什么？工业机器人操作与编程第二次课的教案是什么？",
  "整流滤波稳压如何理解？ROB-OP 的题库答案是什么？",
]
for q in cases:
    res = c1.search(q, "TV-SYN-001", top_k=3)
    print()
    print("Q:", q)
    print("  n=%d reason=%s" % (len(res["citations"]), res["reason"]))
    for c in res["citations"]:
        print("     %s | %s" % (c["chunk_id"], (c.get("rel_path") or "")[-42:]))

print()
print("="*78)
print("对照：C2 身份问 C1 独占课程内容")
print("="*78)
c2 = svc_for("C2-SYN")
for q in ["工业机器人操作与编程的示教器是什么？电子技术的整流滤波原理是什么？"]:
    res = c2.search(q, "TV-SYN-OTHER-CLASS", top_k=3)
    print("Q:", q)
    print("  n=%d reason=%s" % (len(res["citations"]), res["reason"]))
    for c in res["citations"]:
        print("     %s | %s" % (c["chunk_id"], (c.get("rel_path") or "")[-42:]))