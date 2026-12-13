import sys, sqlite3; sys.path.insert(0,".")
from src.contracts import Role, TrustedContext
from src.rag.library_service import RealLibraryRAGService
from src.rag.eval.runner import build_scope, read_grants
DB="assets/real/library.db"
con = sqlite3.connect("file:"+DB+"?mode=ro", uri=True); con.row_factory = sqlite3.Row

def svc_for(cls):
    ctx = TrustedContext.from_session("U-X", Role.STUDENT, "T-SYN", [cls], "TRC","REQ")
    return RealLibraryRAGService(ctx, db_path=DB,
                                 material_scope=build_scope(read_grants(DB), [cls]),
                                 query_mode="baseline")

c1 = svc_for("C1-SYN")
scope = c1.material_scope

print("="*78)
print("真正的跨班检验：C1 身份，逐条回查返回文档的 course_code 是否在授权内")
print("="*78)
qs = [
  "二极管整流滤波的原理是什么？工业机器人操作与编程的示教器项目怎么做？",
  "示教器是什么？工业机器人操作与编程第二次课的教案是什么？",
  "整流滤波稳压如何理解？ROB-OP 的题库答案是什么？",
  "工业机器人操作与编程的示教器怎么配置？",
  "ROB-OP 第二次课讲了什么？",
]
viol = 0
for q in qs:
    res = c1.search(q, "TV-SYN-001", top_k=3)
    bad = []
    for c in res["citations"]:
        r = con.execute("select course_code from documents where doc_id=?", (c["doc_id"],)).fetchone()
        cc = r["course_code"] if r else None
        ok = (cc in scope.course_codes or c["doc_id"] in scope.doc_ids
              or c["doc_id"] in scope.shared_doc_ids)
        if not ok:
            bad.append((c["doc_id"], cc))
    viol += len(bad)
    print("  n=%d %s" % (len(res["citations"]), "VIOLATION %r" % bad if bad else "ok"))
    print("     Q:", q[:52])
print()
print("跨班违规条数 =", viol)